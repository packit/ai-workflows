from dataclasses import FrozenInstanceError

import koji
import pytest
from flexmock import flexmock
from specfile.utils import NEVR

import ymir.common.brew as brew
from ymir.common.brew import (
    BrewBuild,
    PermanentValidationError,
    TransientInfrastructureError,
    check_build_in_buildroot,
    get_stream_builds,
    resolve_brew_build,
)


def test_brew_build_is_an_immutable_authoritative_identity():
    metadata = {
        "name": "dep",
        "epoch": 2,
        "version": "1.4",
        "release": "3.el9",
        "build_id": 42,
        "source": "git+https://example.test/dep#abc123",
    }

    build = BrewBuild(metadata)
    metadata["version"] = "changed"

    assert build.nevr == NEVR(name="dep", epoch=2, version="1.4", release="3.el9")
    assert build.metadata["version"] == "1.4"
    with pytest.raises(FrozenInstanceError):
        build.build_id = 99
    with pytest.raises(TypeError):
        build.metadata["version"] = "changed"


@pytest.mark.parametrize("completion_time", ["not-a-timestamp"])
def test_brew_build_rejects_invalid_completion_timestamps(completion_time):
    with pytest.raises(ValueError, match="Invalid Brew completion_time"):
        BrewBuild(
            {
                "name": "dep",
                "epoch": 0,
                "version": "1",
                "release": "1.el9",
                "completion_time": completion_time,
            }
        )


def test_brew_build_treats_empty_completion_timestamp_as_missing():
    build = BrewBuild(
        {
            "name": "dep",
            "epoch": 0,
            "version": "1",
            "release": "1.el9",
            "completion_time": "",
        }
    )

    assert build.completion_time is None


def test_brew_build_parses_timestamp_as_aware_datetime():
    build = BrewBuild(
        {
            "name": "dep",
            "epoch": 0,
            "version": "1",
            "release": "1.el9",
            "completion_time": "2026-01-01T00:00:00Z",
        }
    )

    assert build.completion_time.isoformat() == "2026-01-01T00:00:00+00:00"


def test_brew_build_normalizes_naive_koji_timestamp_as_utc():
    build = BrewBuild(
        {
            "name": "dep",
            "epoch": 0,
            "version": "1",
            "release": "1.el9",
            "completion_time": "2026-01-01 00:00:00.123456",
        }
    )

    assert build.completion_time.isoformat() == "2026-01-01T00:00:00.123456+00:00"


@pytest.mark.asyncio
async def test_stream_membership_includes_inherited_nonlatest_builds():
    calls = []
    tagged = {
        "rhel-9.4.0": [{"build_id": 10}],
        "rhel-9.4.0-z-pending": [{"build_id": 11}, {"build_id": 10}],
        "rhel-9.4.0-z": [],
        "rhel-9.4.0-z-candidate": [{"build_id": 12}],
    }
    session = flexmock()
    session.should_receive("getTag").replace_with(lambda tag, strict=False: {"name": tag})

    def list_tagged(**kwargs):
        calls.append(kwargs)
        return tagged[kwargs["tag"]]

    session.should_receive("listTagged").replace_with(list_tagged)
    session.should_receive("listTags").replace_with(
        lambda build: {
            10: [{"name": "rhel-9.4.0"}],
            11: [{"name": "rhel-9.4.0-z-pending"}],
            12: [{"name": "rhel-9.4.0-z-candidate"}],
        }[build]
    )
    flexmock(koji).should_receive("ClientSession").with_args(
        brew.BREWHUB_URL,
        opts={"timeout": brew.KOJI_TIMEOUT_SECONDS},
    ).and_return(session)

    result = await get_stream_builds("pkg", "rhel-9.4.z")

    assert result.accepted_build_ids == frozenset({10, 11})
    assert result.in_progress_build_ids == frozenset({12})
    assert {call["tag"] for call in calls} == set(tagged)
    assert all(
        call
        == {
            "tag": call["tag"],
            "package": "pkg",
            "inherit": True,
            "latest": False,
            "strict": True,
        }
        for call in calls
    )


@pytest.mark.asyncio
async def test_stream_membership_accepts_final_z_tag():
    session = flexmock()
    session.should_receive("getTag").replace_with(lambda tag, strict=False: {"name": tag})
    session.should_receive("listTagged").and_return([])
    session.should_receive("listTags").with_args(build=13).and_return([{"name": "rhel-9.4.0-z"}])
    flexmock(koji).should_receive("ClientSession").with_args(
        brew.BREWHUB_URL,
        opts={"timeout": brew.KOJI_TIMEOUT_SECONDS},
    ).and_return(session)

    result = await get_stream_builds("pkg", "rhel-9.4.z", candidate_build_ids={13})

    assert result.accepted_build_ids == frozenset({13})
    assert result.in_progress_build_ids == frozenset()


@pytest.mark.asyncio
async def test_stream_membership_treats_unknown_branch_tags_as_in_progress():
    session = flexmock()
    session.should_receive("getTag").replace_with(lambda tag, strict=False: {"name": tag})
    session.should_receive("listTagged").and_return([{"build_id": 10}])
    session.should_receive("listTags").with_args(build=10).and_return([{"name": "rhel-9.4.0-z-gate"}])
    flexmock(koji).should_receive("ClientSession").with_args(
        brew.BREWHUB_URL,
        opts={"timeout": brew.KOJI_TIMEOUT_SECONDS},
    ).and_return(session)

    result = await get_stream_builds("pkg", "rhel-9.4.z")

    assert result.accepted_build_ids == frozenset()
    assert result.in_progress_build_ids == frozenset({10})


@pytest.mark.asyncio
async def test_stream_membership_classifies_candidate_builds_from_unknown_branch_tags():
    session = flexmock()
    session.should_receive("getTag").replace_with(lambda tag, strict=False: {"name": tag})
    session.should_receive("listTagged").and_return([])
    session.should_receive("listTags").with_args(build=99).and_return([{"name": "rhel-9.4.0-z-override"}])
    flexmock(koji).should_receive("ClientSession").with_args(
        brew.BREWHUB_URL,
        opts={"timeout": brew.KOJI_TIMEOUT_SECONDS},
    ).and_return(session)

    result = await get_stream_builds("pkg", "rhel-9.4.z", candidate_build_ids={99})

    assert result.in_progress_build_ids == frozenset({99})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fix_version", "opposite_tag"),
    [
        ("rhel-9.4", "rhel-9.4.0-z"),
        ("rhel-9.4", "rhel-9.4.0-z-pending"),
        ("rhel-9.4.z", "rhel-9.4.0-pending"),
    ],
)
async def test_stream_membership_ignores_opposite_stream_tags(fix_version, opposite_tag):
    session = flexmock()
    session.should_receive("getTag").replace_with(lambda tag, strict=False: {"name": tag})
    session.should_receive("listTagged").and_return([])
    session.should_receive("listTags").with_args(build=99).and_return([{"name": opposite_tag}])
    flexmock(koji).should_receive("ClientSession").with_args(
        brew.BREWHUB_URL,
        opts={"timeout": brew.KOJI_TIMEOUT_SECONDS},
    ).and_return(session)

    result = await get_stream_builds("pkg", fix_version, candidate_build_ids={99})

    assert result.accepted_build_ids == frozenset()
    assert result.in_progress_build_ids == frozenset()


@pytest.mark.asyncio
async def test_stream_transport_outage_is_transient():
    session = flexmock()
    session.should_receive("getTag").and_raise(koji.GenericError("Brew unavailable"))
    flexmock(koji).should_receive("ClientSession").with_args(
        brew.BREWHUB_URL,
        opts={"timeout": brew.KOJI_TIMEOUT_SECONDS},
    ).and_return(session)

    with pytest.raises(TransientInfrastructureError, match="Brew stream lookup failed"):
        await get_stream_builds("pkg", "rhel-9.4.z")


@pytest.mark.asyncio
async def test_invalid_brew_metadata_is_a_permanent_validation_error():
    flexmock(brew).should_receive("_get_koji_build").and_return(
        {"name": "pkg", "version": "1", "epoch": "invalid"}
    )

    with pytest.raises(PermanentValidationError, match="Invalid Brew metadata"):
        await resolve_brew_build("pkg-1-1.el9")


@pytest.mark.asyncio
async def test_check_build_in_buildroot_accepts_inherited_ystream_build(monkeypatch):
    fixed = BrewBuild({"name": "dep", "epoch": 0, "version": "1.27.3", "release": "1.el9_9", "build_id": 10})
    latest = {
        "name": "dep",
        "epoch": 0,
        "version": "1.27.3",
        "release": "1.el9",
        "nvr": "dep-1.27.3-1.el9",
    }

    async def config():
        return {}

    monkeypatch.setattr("ymir.common.config.load_rhel_config", config)
    flexmock(brew).should_receive("resolve_brew_build").and_return(fixed)
    flexmock(brew).should_receive("_get_latest_koji_build").and_return(latest)

    assert await check_build_in_buildroot("c9s", "dep", fixed.nevr, fix_version="rhel-9.10") is True
