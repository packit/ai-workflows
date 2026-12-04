"""Tests for the workstream attribute on traces."""

import pytest

from ymir.agents import observability


class _RecordingSpan:
    """Minimal Span stand-in that records attributes."""

    name = "tool.example"

    def __init__(self) -> None:
        self.attributes: dict[str, object] = {}

    def is_recording(self) -> bool:
        return True

    def set_attribute(self, key: str, value: object) -> None:
        self.attributes[key] = value


@pytest.fixture(autouse=True)
def _clear_sustaining(monkeypatch):
    monkeypatch.delenv("SUSTAINING", raising=False)


def test_workstream_follows_the_sustaining_env(monkeypatch):
    assert observability._workstream() == "PE"
    monkeypatch.setenv("SUSTAINING", "true")
    assert observability._workstream() == "SE"


def test_on_start_stamps_every_span_with_the_workstream():
    processor = observability.AgentSpanProcessor(workstream="SE")
    span = _RecordingSpan()

    processor.on_start(span, None)

    assert span.attributes[observability.WORKSTREAM_ATTRIBUTE] == "SE"


def test_default_processor_uses_the_deployment_workstream(monkeypatch):
    monkeypatch.setenv("SUSTAINING", "true")
    processor = observability.AgentSpanProcessor()
    span = _RecordingSpan()

    processor.on_start(span, None)

    assert span.attributes[observability.WORKSTREAM_ATTRIBUTE] == "SE"


def test_shared_controller_does_not_infer_a_workstream():
    processor = observability.AgentSpanProcessor(include_workstream=False)
    span = _RecordingSpan()
    processor.on_start(span, None)
    assert observability.WORKSTREAM_ATTRIBUTE not in span.attributes


def test_explicit_span_workstream_is_preserved():
    processor = observability.AgentSpanProcessor(workstream="PE")
    span = _RecordingSpan()
    span.attributes[observability.WORKSTREAM_ATTRIBUTE] = "SE"
    processor.on_start(span, None)
    assert span.attributes[observability.WORKSTREAM_ATTRIBUTE] == "SE"
