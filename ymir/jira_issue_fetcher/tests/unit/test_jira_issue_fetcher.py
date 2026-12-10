import asyncio
import json
import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
import requests
from flexmock import flexmock

import ymir.jira_issue_fetcher.jira_issue_fetcher as jira_issue_fetcher_impl
from ymir.common.constants import JIRA_SEARCH_PATH, YMIR_COMMENT_MARKER, JiraLabels, RedisQueues
from ymir.common.issue_lock import LOCK_KEY_PREFIX, WORKFLOW_LOCK_PREFIXES
from ymir.common.models import (
    BackportData,
    ClarificationNeededData,
    ErrorData,
    NotAffectedData,
    OpenEndedAnalysisData,
    PostponedData,
    RebaseData,
    ReproducerInputSchema,
    Resolution,
    Task,
    TriageOutputSchema,
)
from ymir.jira_issue_fetcher.jira_issue_fetcher import JiraIssueFetcher


@pytest.fixture
def mock_env_vars(monkeypatch):
    """Mock environment variables."""
    monkeypatch.setenv("JIRA_URL", "https://jira.test.com")
    monkeypatch.setenv("JIRA_EMAIL", "test@example.com")
    monkeypatch.setenv("JIRA_TOKEN", "test_token")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379")
    monkeypatch.setenv("QUERY", 'filter = "Jotnar_1000_packages"')


@pytest.fixture
def fetcher(mock_env_vars):
    """Create a JiraIssueFetcher instance with mocked environment."""
    return JiraIssueFetcher()


async def _empty_async_iter(*_args, **_kwargs):
    return
    yield


@pytest.fixture(autouse=True)
def deterministic_task_execution_id():
    """Keep serialized Task expectations stable while exercising queue behavior."""
    field = Task.model_fields["execution_id"]
    default_factory = field.default_factory
    field.default_factory = lambda: UUID(int=0)
    Task.model_rebuild(force=True)
    yield
    field.default_factory = default_factory
    Task.model_rebuild(force=True)


def _lock_keys_async_iter(*issue_keys):
    async def _iter(*_args, **_kwargs):
        for key in issue_keys:
            yield f"{LOCK_KEY_PREFIX}{key}".encode()

    return _iter


@pytest.fixture
def mock_redis_context():
    """Create a mock Redis context manager for testing."""
    # Create mock Redis object
    mock_redis = flexmock()
    mock_redis.should_receive("scan_iter").and_return(_empty_async_iter())

    @asynccontextmanager
    async def mock_context_manager(*_, **__):
        yield mock_redis

    # Mock the redis_client function in the jira_issue_fetcher module where it's imported
    flexmock(jira_issue_fetcher_impl).should_receive("redis_client").replace_with(mock_context_manager)
    return mock_redis, mock_context_manager


def create_async_mock_return_value(value):
    """Create a mock awaitable that returns the given value when awaited."""

    async def async_return():
        return value

    return async_return()


def test_init(mock_env_vars):
    """Test JiraIssueFetcher initialization."""
    fetcher = JiraIssueFetcher()

    assert fetcher.jira_url == "https://jira.test.com"
    assert fetcher.redis_url == "redis://localhost:6379"
    assert fetcher.query == 'filter = "Jotnar_1000_packages"'
    assert fetcher.max_results_per_page == 500
    assert fetcher.headers["Authorization"].startswith("Basic ")
    assert fetcher.skip_modular is True
    assert fetcher.queue_depth_threshold is None


def test_init_queue_depth_threshold(mock_env_vars, monkeypatch):
    """QUEUE_DEPTH_THRESHOLD is parsed to an int when set."""
    monkeypatch.setenv("QUEUE_DEPTH_THRESHOLD", "15")
    fetcher = JiraIssueFetcher()

    assert fetcher.queue_depth_threshold == 15


@pytest.mark.asyncio
async def test_rate_limit(fetcher):
    """Test rate limiting functionality."""
    flexmock(time).should_receive("time").and_return(0.0, 0.2).one_by_one()

    # Mock asyncio.sleep to return an awaitable coroutine
    async def mock_sleep(sleep_time):
        pass

    flexmock(asyncio).should_receive("sleep").and_return(mock_sleep(0.2)).once()

    fetcher.last_request_time = 0.0
    await fetcher._rate_limit()

    # Should have updated last_request_time
    assert fetcher.last_request_time == 0.2


def test_make_request_with_retries_success(fetcher):
    """Test successful HTTP request."""
    mock_response = flexmock()
    mock_response.should_receive("raise_for_status").once()
    mock_response.should_receive("json").and_return({"issues": []}).once()
    mock_response.status_code = 200

    flexmock(requests).should_receive("post").with_args(
        f"https://jira.test.com/{JIRA_SEARCH_PATH}",
        json={"jql": "test query", "startAt": 0, "maxResults": 50},
        headers=fetcher.headers,
        timeout=90,
    ).and_return(mock_response).once()

    result = fetcher._make_request_with_retries(
        f"https://jira.test.com/{JIRA_SEARCH_PATH}",
        {"jql": "test query", "startAt": 0, "maxResults": 50},
    )

    assert result == {"issues": []}


def test_make_request_with_retries_rate_limited(fetcher):
    """Test HTTP request with rate limiting (429 error)."""
    mock_response = flexmock()
    mock_response.status_code = 429

    flexmock(requests).should_receive("post").and_return(mock_response)
    flexmock(requests.HTTPError)

    # Mock the logger that's defined in the jira_issue_fetcher module
    mock_logger = flexmock()
    mock_logger.should_receive("warning")
    flexmock(sys.modules["ymir.jira_issue_fetcher.jira_issue_fetcher"]).should_receive("logger").and_return(
        mock_logger
    )

    with pytest.raises(requests.HTTPError):
        fetcher._make_request_with_retries(f"https://jira.test.com/{JIRA_SEARCH_PATH}", {"jql": "test query"})


@pytest.mark.asyncio
async def test_search_issues_single_page(fetcher):
    """Test searching issues with single page result."""
    mock_issues = [
        {"key": "TEST-1", "fields": {"labels": []}},
        {"key": "TEST-2", "fields": {"labels": [JiraLabels.RETRY_NEEDED.value]}},
    ]

    # Mock _rate_limit to return an awaitable coroutine
    async def mock_rate_limit():
        pass

    flexmock(fetcher).should_receive("_rate_limit").and_return(mock_rate_limit()).once()
    flexmock(fetcher).should_receive("_make_request_with_retries").with_args(
        f"https://jira.test.com/{JIRA_SEARCH_PATH}",
        json_data={
            "jql": 'filter = "Jotnar_1000_packages"',
            "maxResults": 500,
            "fields": [
                "key",
                "summary",
                "labels",
                "components",
                "customfield_10669",
                "fixVersions",
                "updated",
            ],
        },
    ).and_return(
        {
            "issues": mock_issues,
            "total": 2,
        }
    ).once()

    result = await fetcher.search_issues()

    assert len(result) == 2
    assert result[0]["key"] == "TEST-1"
    assert result[1]["key"] == "TEST-2"


@pytest.mark.asyncio
async def test_search_issues_multiple_pages(fetcher):
    """Test searching issues with pagination."""
    mock_issues_page1 = [{"key": "TEST-1", "fields": {"labels": []}}]
    mock_issues_page2 = [{"key": "TEST-2", "fields": {"labels": []}}]

    # Mock _rate_limit to return an awaitable coroutine, we can't reuse an awaitable coroutine
    async def mock_rate_limit_1():
        pass

    async def mock_rate_limit_2():
        pass

    flexmock(fetcher).should_receive("_rate_limit").and_return(mock_rate_limit_1()).and_return(
        mock_rate_limit_2()
    )
    flexmock(fetcher).should_receive("_make_request_with_retries").and_return(
        {
            "issues": mock_issues_page1,
            "total": 2,
            "nextPageToken": "page2token",
        }
    ).and_return(
        {
            "issues": mock_issues_page2,
            "total": 2,
        }
    )

    # Override max results for this test
    fetcher.max_results_per_page = 1

    result = await fetcher.search_issues()

    assert len(result) == 2


@pytest.mark.asyncio
async def test_get_existing_issue_keys(fetcher, mock_redis_context):
    """Test getting existing issue keys from Redis queues.

    Both triage_queue and triage_queue_todo must contribute to the
    dedup set — otherwise priority-queue items would be invisible and
    the fetcher would re-push them on every sweep.
    """
    # Create actual Task and TriageInputSchema instances
    triage_task_json = json.dumps({"metadata": {"issue": "EXISTING-1"}, "attempts": 0})
    todo_task_json = json.dumps(
        {"metadata": {"issue": "EXISTING-TODO-1"}, "attempts": 0, "user_triggered": True}
    )

    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value({"EXISTING-1", "EXISTING-TODO-1"})
    )
    # Dynamically mock every queue so the test stays robust against future
    # additions to RedisQueues. The two triage queues return seeded tasks;
    # everything else is empty.
    for queue in RedisQueues.all_queues() - {
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
    }:
        if queue == RedisQueues.TRIAGE_QUEUE.value:
            mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
                create_async_mock_return_value([triage_task_json])
            )
        elif queue == RedisQueues.TRIAGE_QUEUE_TODO.value:
            mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
                create_async_mock_return_value([todo_task_json])
            )
        else:
            mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
                create_async_mock_return_value([])
            )

    result = await fetcher._get_existing_issue_keys(mock_redis)

    assert "EXISTING-1" in result
    assert "EXISTING-TODO-1" in result


@pytest.mark.asyncio
async def test_get_existing_issue_keys_fails_closed_when_atomic_snapshot_fails(fetcher, mock_redis_context):
    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_raise(
        ConnectionError("Redis unavailable")
    )
    mock_redis.should_receive("lrange").never()

    with pytest.raises(ConnectionError, match="Redis unavailable"):
        await fetcher._get_existing_issue_keys(mock_redis)


@pytest.mark.asyncio
async def test_get_existing_issue_keys_includes_reproducer_queues(fetcher, mock_redis_context):
    """Queued reproducer tasks must be visible to the duplicate/stale guard.

    Without a match arm for reproducer_queue / _todo, a stale-looking
    ymir_reproducer_in_progress would be flipped even while work is still
    sitting in Redis.
    """
    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value({"RHEL-REPRO-1", "RHEL-REPRO-TODO"})
    )
    for queue in RedisQueues.all_queues() - {
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
        RedisQueues.REPRODUCER_QUEUE.value,
        RedisQueues.REPRODUCER_QUEUE_TODO.value,
    }:
        mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
            create_async_mock_return_value([])
        )

    result = await fetcher._get_existing_issue_keys(mock_redis)

    assert "RHEL-REPRO-1" in result
    assert "RHEL-REPRO-TODO" in result


@pytest.mark.asyncio
async def test_get_existing_issue_keys_handles_error_list_entry_wrapper(fetcher, mock_redis_context):
    """error_list entries pushed as ErrorListEntry (queue/task/error_id wrapper)

    must still be deduped by jira_issue, same as legacy bare-ErrorData entries.
    """
    wrapped_entry_json = json.dumps(
        {
            "error_id": 1,
            "timestamp": "2026-01-01T00:00:00Z",
            "queue": "rebase_queue_c9s",
            "task": {"metadata": {"issue": "RHEL-WRAPPED"}, "attempts": 3, "user_triggered": False},
            "error": {"details": "boom", "jira_issue": "RHEL-WRAPPED"},
        }
    )

    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    for queue in RedisQueues.all_queues() - {
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
    }:
        if queue == RedisQueues.ERROR_LIST.value:
            mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
                create_async_mock_return_value([wrapped_entry_json])
            )
        else:
            mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
                create_async_mock_return_value([])
            )

    result = await fetcher._get_existing_issue_keys(mock_redis)

    assert "RHEL-WRAPPED" in result


@pytest.mark.asyncio
async def test_push_issues_to_queue(fetcher, mock_redis_context):
    """Test pushing new issues to the triage queue."""
    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    # Create a real task and get its JSON representation
    task = Task.from_issue("NEW-1")
    task_json = task.to_json()

    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task_json).and_return(
        create_async_mock_return_value(1)
    ).once()

    issues = [{"key": "NEW-1", "fields": {"labels": []}}]
    existing_keys = set()

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(existing_keys)
    )

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_push_issues_to_queue_skip_existing(fetcher, mock_redis_context):
    """Test that existing issues are skipped."""
    mock_redis, _ = mock_redis_context

    issues = [
        {"key": "EXISTING-1", "fields": {"labels": []}},
        {"key": "NEW-1", "fields": {"labels": []}},
    ]
    existing_keys = {"EXISTING-1"}

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(existing_keys)
    )

    # Create a real task and get its JSON representation
    task = Task.from_issue("NEW-1")
    task_json = task.to_json()

    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task_json).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1  # Only NEW-1 should be pushed


@pytest.mark.asyncio
async def test_push_issues_to_queue_skip_labeled_issues(fetcher, mock_redis_context):
    """Test that issues with ymir labels (except retry_needed) are skipped."""
    mock_redis, _ = mock_redis_context

    issues = [
        {"key": "LABELED-1", "fields": {"labels": [JiraLabels.TRIAGED_REBASE.value]}},
        {"key": "RETRY-1", "fields": {"labels": [JiraLabels.RETRY_NEEDED.value]}},
        {"key": "CLEAN-1", "fields": {"labels": []}},
    ]
    existing_keys = set()

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(existing_keys)
    )

    # RETRY-1 must have its trigger label flipped atomically before enqueue.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "RETRY-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.RETRY_NEEDED.value],
    ).once()

    # Create real tasks and get their JSON representations
    task1 = Task.from_issue("RETRY-1")
    task2 = Task.from_issue("CLEAN-1")
    task1_json = task1.to_json()
    task2_json = task2.to_json()

    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task1_json).and_return(
        create_async_mock_return_value(1)
    ).once()
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task2_json).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 2  # RETRY-1 and CLEAN-1 should be pushed


@pytest.mark.asyncio
async def test_push_issues_to_queue_skip_modular(fetcher, mock_redis_context):
    """Test that modular issues are skipped."""
    mock_redis, _ = mock_redis_context

    issues = [
        {"key": "MOD-1", "fields": {"labels": [], "customfield_10669": "perl:5.32/perl-IO-Socket-SSL"}},
        {"key": "MOD-2", "fields": {"labels": [], "customfield_10669": "nodejs:18/nodejs"}},
        {"key": "REG-1", "fields": {"labels": [], "customfield_10669": "regular-component"}},
        {"key": "REG-2", "fields": {"labels": [], "customfield_10669": None}},
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    task1 = Task.from_issue("REG-1")
    task2 = Task.from_issue("REG-2")
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task1.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task2.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 2


@pytest.mark.asyncio
async def test_push_issues_to_queue_enqueue_modular(mock_env_vars, monkeypatch, mock_redis_context):
    """Test that modular issues are enqueued when SKIP_MODULAR=false."""
    monkeypatch.setenv("SKIP_MODULAR", "false")
    fetcher = JiraIssueFetcher()
    mock_redis, _ = mock_redis_context

    issues = [
        {"key": "MOD-1", "fields": {"labels": [], "customfield_10669": "perl:5.32/perl-IO-Socket-SSL"}},
        {"key": "REG-1", "fields": {"labels": [], "customfield_10669": "regular-component"}},
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    task_mod = Task.from_issue("MOD-1")
    task_reg = Task.from_issue("REG-1")
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, task_mod.to_json()
    ).and_return(create_async_mock_return_value(1)).once()
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, task_reg.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 2


@pytest.mark.asyncio
async def test_push_issues_to_queue_ymir_todo_bypasses_skip_modular(fetcher, mock_redis_context):
    """ymir_todo label lets modular issues through even when SKIP_MODULAR is true."""
    mock_redis, _ = mock_redis_context
    assert fetcher.skip_modular is True

    issues = [
        {
            "key": "MOD-TODO",
            "fields": {
                "labels": ["ymir_todo"],
                "customfield_10669": "postgresql:16/postgis",
            },
        },
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "MOD-TODO", label=JiraLabels.TODO.value
    ).and_return(True)
    flexmock(fetcher).should_receive("_edit_jira_labels").once()

    task = Task.from_issue("MOD-TODO", user_triggered=True)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE_TODO.value, task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)
    assert result == 1


@pytest.mark.asyncio
async def test_push_issues_to_queue_skip_ignored_components(fetcher, mock_redis_context):
    """Test that issues with ignored components are skipped."""
    mock_redis, _ = mock_redis_context

    fetcher.ignored_components = {"kernel", "glibc"}

    issues = [
        {"key": "IGN-1", "fields": {"labels": [], "components": [{"name": "kernel"}]}},
        {"key": "IGN-2", "fields": {"labels": [], "components": [{"name": "glibc"}]}},
        {"key": "OK-1", "fields": {"labels": [], "components": [{"name": "bash"}]}},
        {"key": "OK-2", "fields": {"labels": [], "components": []}},
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    task1 = Task.from_issue("OK-1")
    task2 = Task.from_issue("OK-2")
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task1.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task2.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 2


@pytest.mark.asyncio
async def test_get_queue_depth_includes_delayed_retries(fetcher, mock_redis_context):
    """Delayed tasks consume backlog capacity before they are promoted."""
    mock_redis, _ = mock_redis_context

    mock_redis.should_receive("eval").with_args(
        "return redis.call('LLEN', KEYS[1]) + redis.call('LLEN', KEYS[2]) + redis.call('ZCARD', KEYS[3])",
        3,
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_DELAYED_QUEUE.value,
    ).and_return(create_async_mock_return_value(15))

    depth = await fetcher._get_queue_depth(mock_redis)

    assert depth == 15


@pytest.mark.asyncio
async def test_push_issues_to_queue_max_issues_override_takes_precedence(fetcher, mock_redis_context):
    """max_issues_override, when passed, is used instead of self.max_issues."""
    mock_redis, _ = mock_redis_context

    fetcher.max_issues = 100

    issues = [
        {"key": "RHEL-1", "fields": {"labels": []}},
        {"key": "RHEL-2", "fields": {"labels": []}},
        {"key": "RHEL-3", "fields": {"labels": []}},
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    task1 = Task.from_issue("RHEL-1")
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task1.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues, max_issues_override=1)

    assert result == 1


@pytest.mark.asyncio
async def test_push_issues_to_queue_max_issues(fetcher, mock_redis_context):
    """Test that MAX_ISSUES limits the number of enqueued issues."""
    mock_redis, _ = mock_redis_context

    fetcher.max_issues = 2

    issues = [
        {"key": "ISS-1", "fields": {"labels": []}},
        {"key": "ISS-2", "fields": {"labels": []}},
        {"key": "ISS-3", "fields": {"labels": []}},
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    task1 = Task.from_issue("ISS-1")
    task2 = Task.from_issue("ISS-2")
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task1.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task2.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 2


@pytest.mark.asyncio
async def test_push_issues_to_queue_max_issues_excludes_filtered(fetcher, mock_redis_context):
    """Test that filtered issues don't count towards MAX_ISSUES."""
    mock_redis, _ = mock_redis_context

    fetcher.max_issues = 2

    issues = [
        {"key": "ISS-1", "fields": {"labels": []}},
        {"key": "MOD-1", "fields": {"labels": [], "customfield_10669": "perl:5.32/perl-IO"}},
        {"key": "ISS-2", "fields": {"labels": []}},
        {"key": "ISS-3", "fields": {"labels": []}},
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    task1 = Task.from_issue("ISS-1")
    task2 = Task.from_issue("ISS-2")
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task1.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task2.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 2


@pytest.mark.asyncio
async def test_push_retry_needed_issue(fetcher, mock_redis_context):
    """ymir_retry_needed: flip the label atomically, enqueue without user_triggered."""
    mock_redis, _ = mock_redis_context

    issues = [{"key": "RETRY-1", "fields": {"labels": [JiraLabels.RETRY_NEEDED.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "RETRY-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.RETRY_NEEDED.value],
    ).once()

    # ymir_retry_needed can be set by either a maintainer or an agent retrying a
    # failed run, so user_triggered stays False here — maintainers who want the
    # user-triggered treatment (ack comment, comments on results) use ymir_todo.
    expected_task = Task.from_issue("RETRY-1", user_triggered=False)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_skip_retry_needed_when_in_progress(fetcher, mock_redis_context):
    """ymir_retry_needed + an in-progress label: do not enqueue, do not flip labels."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "RETRY-INPROG-1",
            "fields": {"labels": [JiraLabels.RETRY_NEEDED.value, JiraLabels.TRIAGE_IN_PROGRESS.value]},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_retry_needed_skip_when_label_flip_fails(fetcher, mock_redis_context):
    """If the retry-needed flip raises, skip the Redis push entirely."""
    mock_redis, _ = mock_redis_context

    issues = [{"key": "RETRY-FAIL", "fields": {"labels": [JiraLabels.RETRY_NEEDED.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    flexmock(fetcher).should_receive("_edit_jira_labels").and_raise(
        requests.HTTPError("Jira write failed")
    ).once()

    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.parametrize(
    ("trigger_label", "user_triggered", "issue_key", "expected_queue"),
    [
        (JiraLabels.TODO.value, True, "TODO-DRY", RedisQueues.TRIAGE_QUEUE_TODO.value),
        (JiraLabels.RETRY_NEEDED.value, False, "RETRY-DRY", RedisQueues.TRIAGE_QUEUE.value),
    ],
)
@pytest.mark.asyncio
async def test_dry_run_skips_flip_but_still_pushes(
    monkeypatch,
    mock_env_vars,
    mock_redis_context,
    trigger_label,
    user_triggered,
    issue_key,
    expected_queue,
):
    """DRY_RUN=true: skip the Jira atomic flip for trigger labels, but still push to Redis.

    The pushed Task preserves user_triggered so the agent (also presumably in
    DRY_RUN) sees the same dry-mode flow as it would for a real trigger. The
    queue selection still respects priority: ymir_todo tasks go to
    triage_queue_todo, retry/normal tasks to triage_queue.
    """
    monkeypatch.setenv("DRY_RUN", "true")
    fetcher = JiraIssueFetcher()
    mock_redis, _ = mock_redis_context

    issues = [{"key": issue_key, "fields": {"labels": [trigger_label]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    # For ymir_todo issues the fetcher verifies the label-add author; we don't
    # exercise that path here so unconditionally pass.
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    # Must NOT touch Jira in dry-run mode.
    flexmock(fetcher).should_receive("_edit_jira_labels").never()

    expected_task = Task.from_issue(issue_key, user_triggered=user_triggered)
    mock_redis.should_receive("lpush").with_args(expected_queue, expected_task.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_run_full_workflow(fetcher):
    """Test the complete run workflow."""
    mock_issues = [{"key": "TEST-1", "fields": {"labels": []}}]

    # Mock all the methods
    flexmock(fetcher).should_receive("search_issues").and_return(
        create_async_mock_return_value(mock_issues)
    ).once()
    flexmock(fetcher).should_receive("push_issues_to_queue").with_args(
        mock_issues, max_issues_override=None
    ).and_return(create_async_mock_return_value(1)).once()
    flexmock(fetcher).should_receive("_process_consolidation_labels").with_args(mock_issues).and_return(
        create_async_mock_return_value(0)
    ).once()

    await fetcher.run()


@pytest.mark.asyncio
async def test_run_skips_push_but_still_processes_consolidation_when_at_threshold(
    fetcher, mock_redis_context
):
    """When depth >= threshold, run() still searches and processes consolidation, just skips the push."""
    fetcher.queue_depth_threshold = 15
    mock_issues = [{"key": "RHEL-1", "fields": {"labels": []}}]

    flexmock(fetcher).should_receive("search_issues").and_return(
        create_async_mock_return_value(mock_issues)
    ).once()
    flexmock(fetcher).should_receive("_get_queue_depth").and_return(create_async_mock_return_value(15)).once()
    flexmock(fetcher).should_receive("push_issues_to_queue").never()
    flexmock(fetcher).should_receive("_process_consolidation_labels").with_args(mock_issues).and_return(
        create_async_mock_return_value(0)
    ).once()

    await fetcher.run()


@pytest.mark.asyncio
async def test_run_tops_up_when_below_threshold(fetcher, mock_redis_context):
    """When depth < threshold, run() pushes up to (threshold - depth) issues."""
    fetcher.queue_depth_threshold = 15
    mock_issues = [{"key": "RHEL-1", "fields": {"labels": []}}]

    flexmock(fetcher).should_receive("search_issues").and_return(
        create_async_mock_return_value(mock_issues)
    ).once()
    flexmock(fetcher).should_receive("_get_queue_depth").and_return(create_async_mock_return_value(10)).once()
    flexmock(fetcher).should_receive("push_issues_to_queue").with_args(
        mock_issues, max_issues_override=5
    ).and_return(create_async_mock_return_value(1)).once()
    flexmock(fetcher).should_receive("_process_consolidation_labels").with_args(mock_issues).and_return(
        create_async_mock_return_value(0)
    ).once()

    await fetcher.run()


@pytest.mark.asyncio
async def test_run_full_workflow_with_labeled_issues(fetcher, mock_redis_context):
    """Test the complete run workflow with issues that have different label states."""
    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    # Create test issues with different label states. All of these are
    # *already known to Redis* (added to lists/queues below), so the
    # fetcher's dedup must skip them — except for the explicit retry trigger,
    # which overrides the skip.
    mock_issues = [
        {
            "key": "ISSUE-1",
            "fields": {"labels": []},
        },  # No labels but already in OPEN_ENDED_ANALYSIS_LIST - should be skipped
        {
            "key": "ISSUE-2",
            "fields": {"labels": ["ymir_rebase_in_progress"]},
        },  # Has ymir label - should be skipped
        {
            "key": "ISSUE-3",
            "fields": {"labels": ["ymir_backport_in_progress"]},
        },  # Has ymir label - should be skipped
        {
            "key": "ISSUE-4",
            "fields": {"labels": ["ymir_retry_needed"]},
        },  # Has retry label - should be pushed (retry overrides 'already known')
        {
            "key": "ISSUE-5",
            "fields": {"labels": []},
        },  # No labels but already in CLARIFICATION_NEEDED_QUEUE - should be skipped
        {
            "key": "ISSUE-6",
            "fields": {"labels": ["ymir_completed"]},
        },  # Has ymir label - should be skipped
    ]

    # Create existing issues that are already in Redis queues using the correct data structures
    # Input queues (REBASE_QUEUE, BACKPORT_QUEUE) contain Task objects with triage_agent.State metadata
    # Data queues contain the appropriate schema objects directly

    # Create Task objects for input queues with proper triage_agent.State metadata
    triage_state_for_rebase = {
        "jira_issue": "ISSUE-2",
        "triage_result": {
            "resolution": "rebase",
            "data": RebaseData(
                jira_issue="ISSUE-2",
                package="test-package",
                version="1.0.0",
                justification="Update to latest upstream version",
            ).model_dump(),
        },
    }
    task_for_rebase = Task(metadata=triage_state_for_rebase).model_dump_json()

    triage_state_for_backport = {
        "jira_issue": "ISSUE-3",
        "triage_result": {
            "resolution": "backport",
            "data": BackportData(
                jira_issue="ISSUE-3",
                package="test-package",
                patch_urls=["https://example.com/patch"],
                justification="Security fix",
                cve_id="CVE-2023-1234",
            ).model_dump(),
        },
    }
    task_for_backport = Task(metadata=triage_state_for_backport).model_dump_json()

    # Create schema objects for data queues
    existing_issues = {
        "ISSUE-1": OpenEndedAnalysisData(
            jira_issue="ISSUE-1",
            summary="Issue requires no action",
            recommendation="No action needed.",
        ).model_dump_json(),
        "ISSUE-2": task_for_rebase,  # Task object for input queue
        "ISSUE-3": task_for_backport,  # Task object for input queue
        "ISSUE-4": OpenEndedAnalysisData(
            jira_issue="ISSUE-4",
            summary="Issue requires no action",
            recommendation="No action needed.",
        ).model_dump_json(),
        "ISSUE-5": Task(
            metadata={
                "jira_issue": "ISSUE-5",
                "triage_result": {
                    "resolution": "clarification-needed",
                    "data": ClarificationNeededData(
                        jira_issue="ISSUE-5",
                        findings="Investigation incomplete",
                        additional_info_needed="More details needed",
                    ).model_dump(),
                },
            }
        ).model_dump_json(),
        "ISSUE-6": ErrorData(
            jira_issue="ISSUE-6", details="Build failed"
        ).model_dump_json(),  # Use ErrorData for error_list
    }

    # Mock lrange calls for existing issues distributed across different queues
    # Distribute issues across different queues to test the logic
    mock_redis.should_receive("lrange").with_args(
        RedisQueues.OPEN_ENDED_ANALYSIS_LIST.value, 0, -1
    ).and_return(create_async_mock_return_value([existing_issues["ISSUE-1"], existing_issues["ISSUE-4"]]))

    mock_redis.should_receive("lrange").with_args(RedisQueues.REBASE_QUEUE_C9S.value, 0, -1).and_return(
        create_async_mock_return_value([existing_issues["ISSUE-2"]])
    )

    mock_redis.should_receive("lrange").with_args(RedisQueues.BACKPORT_QUEUE_C9S.value, 0, -1).and_return(
        create_async_mock_return_value([existing_issues["ISSUE-3"]])
    )

    mock_redis.should_receive("lrange").with_args(
        RedisQueues.CLARIFICATION_NEEDED_QUEUE.value, 0, -1
    ).and_return(create_async_mock_return_value([existing_issues["ISSUE-5"]]))

    mock_redis.should_receive("lrange").with_args(RedisQueues.ERROR_LIST.value, 0, -1).and_return(
        create_async_mock_return_value([existing_issues["ISSUE-6"]])
    )

    # Mock every other queue as empty so the test stays robust against
    # future additions to RedisQueues (e.g. the _todo and rebuild queues).
    seeded_queues = {
        RedisQueues.OPEN_ENDED_ANALYSIS_LIST.value,
        RedisQueues.REBASE_QUEUE_C9S.value,
        RedisQueues.BACKPORT_QUEUE_C9S.value,
        RedisQueues.CLARIFICATION_NEEDED_QUEUE.value,
        RedisQueues.ERROR_LIST.value,
    }
    for queue in RedisQueues.all_queues() - {
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
    }:
        if queue not in seeded_queues:
            mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
                create_async_mock_return_value([])
            )

    # ISSUE-4 has ymir_retry_needed → atomic label flip before enqueue.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "ISSUE-4",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.RETRY_NEEDED.value],
    ).once()

    # Only ISSUE-4 should be pushed: ymir_retry_needed explicitly overrides
    # the "already known to Redis" skip. The two no-label issues
    # (ISSUE-1, ISSUE-5) are already tracked in Redis lists, so the fetcher
    # leaves them alone instead of double-pushing. The ymir-labelled issues
    # (ISSUE-2, ISSUE-3, ISSUE-6) are skipped because they have terminal
    # markers indicating processing is already happening or done.
    task4 = Task.from_issue("ISSUE-4")
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE.value, task4.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    # Mock the methods that are called internally
    flexmock(fetcher).should_receive("search_issues").and_return(
        create_async_mock_return_value(mock_issues)
    ).once()

    # Run the workflow
    await fetcher.run()


@pytest.mark.parametrize(
    ("labels", "user_triggered", "expected_queue", "label_to_remove"),
    [
        # Fresh issue with no labels → normal queue
        ([], False, RedisQueues.TRIAGE_QUEUE.value, None),
        # ymir_todo trigger → priority queue
        ([JiraLabels.TODO.value], True, RedisQueues.TRIAGE_QUEUE_TODO.value, JiraLabels.TODO.value),
        # ymir_retry_needed trigger → normal queue (not priority)
        (
            [JiraLabels.RETRY_NEEDED.value],
            False,
            RedisQueues.TRIAGE_QUEUE.value,
            JiraLabels.RETRY_NEEDED.value,
        ),
    ],
)
@pytest.mark.asyncio
async def test_push_routes_to_priority_queue_for_user_triggered(
    fetcher, mock_redis_context, labels, user_triggered, expected_queue, label_to_remove
):
    """Queue routing: ymir_todo → triage_queue_todo (priority); others → triage_queue."""
    mock_redis, _ = mock_redis_context
    issue_key = "ROUTE-1"

    issues = [{"key": issue_key, "fields": {"labels": labels}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    if label_to_remove:
        flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
            issue_key,
            add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
            remove=[label_to_remove],
        ).once()
    else:
        flexmock(fetcher).should_receive("_edit_jira_labels").never()

    expected_task = Task.from_issue(issue_key, user_triggered=user_triggered)
    mock_redis.should_receive("lpush").with_args(expected_queue, expected_task.to_json()).and_return(
        create_async_mock_return_value(1)
    ).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_push_user_triggered_issue(fetcher, mock_redis_context):
    """ymir_todo on an otherwise clean issue: enqueue as user_triggered, flip the label."""
    mock_redis, _ = mock_redis_context

    issues = [{"key": "TODO-1", "fields": {"labels": [JiraLabels.TODO.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    # Author verification passes — label was added by a Red Hat Employee.
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-1", label=JiraLabels.TODO.value
    ).and_return(True).once()

    # The critical label flip must be invoked before the Redis push.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.TODO.value],
    ).once()

    expected_task = Task.from_issue("TODO-1", user_triggered=True)
    # ymir_todo-triggered tasks go to the priority queue so they jump ahead of
    # normal-flow tasks in the triage agent's BRPOP order.
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE_TODO.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_skip_user_triggered_when_in_progress(fetcher, mock_redis_context):
    """ymir_todo on an issue already in-progress: do not enqueue, do not flip labels."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "TODO-INPROG-1",
            "fields": {"labels": [JiraLabels.TODO.value, JiraLabels.TRIAGE_IN_PROGRESS.value]},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    # in_progress short-circuits before author verification runs.
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").never()
    # _edit_jira_labels must NOT be called for an in-progress issue.
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    # lpush must NOT be called either.
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_skip_user_triggered_when_not_rh_employee(fetcher, mock_redis_context):
    """ymir_todo added by a non-RH user: skip the issue, remove the bogus label,
    do not push."""
    mock_redis, _ = mock_redis_context

    issues = [{"key": "TODO-EXT-1", "fields": {"labels": [JiraLabels.TODO.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-EXT-1", label=JiraLabels.TODO.value
    ).and_return(False).once()
    # Bogus label is removed so the per-sweep verification cost doesn't repeat
    # forever. No Redis push.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-EXT-1", add=[], remove=[JiraLabels.TODO.value]
    ).once()
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_user_triggered_skip_when_label_flip_fails(fetcher, mock_redis_context):
    """If the atomic label flip raises after retries, skip the Redis push entirely."""
    mock_redis, _ = mock_redis_context

    issues = [{"key": "TODO-FAIL", "fields": {"labels": [JiraLabels.TODO.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-FAIL", label=JiraLabels.TODO.value
    ).and_return(True).once()

    flexmock(fetcher).should_receive("_edit_jira_labels").and_raise(
        requests.HTTPError("Jira write failed")
    ).once()

    # No push must occur — pushing without the in-progress marker would cause
    # the next sweep to re-enqueue the same issue.
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_push_triage_only_issue(fetcher, mock_redis_context):
    """ymir_todo_triage: enqueue as user_triggered and triage_only, flip the label."""
    mock_redis, _ = mock_redis_context

    issues = [{"key": "TODO-TRIAGE-1", "fields": {"labels": [JiraLabels.TODO_TRIAGE.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-TRIAGE-1", label=JiraLabels.TODO_TRIAGE.value
    ).and_return(True).once()

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-TRIAGE-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.TRIAGE_ONLY.value],
        remove=[JiraLabels.TODO_TRIAGE.value],
    ).once()

    expected_task = Task.from_issue("TODO-TRIAGE-1", user_triggered=True, triage_only=True)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE_TODO.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_push_both_triggers_runs_full_pipeline(fetcher, mock_redis_context):
    """ymir_todo wins over ymir_todo_triage, and both trigger labels are consumed."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "TODO-BOTH-1",
            "fields": {"labels": [JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value]},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    # Each present trigger is verified independently.
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-BOTH-1", label=JiraLabels.TODO.value
    ).and_return(True).once()
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-BOTH-1", label=JiraLabels.TODO_TRIAGE.value
    ).and_return(True).once()

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-BOTH-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value],
    ).once()

    expected_task = Task.from_issue("TODO-BOTH-1", user_triggered=True, triage_only=False)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE_TODO.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_push_authorized_triage_trigger_despite_unauthorized_todo(fetcher, mock_redis_context):
    """An outsider's ymir_todo must not discard an employee's ymir_todo_triage."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "TODO-BOTH-2",
            "fields": {"labels": [JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value]},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-BOTH-2", label=JiraLabels.TODO.value
    ).and_return(False).once()
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-BOTH-2", label=JiraLabels.TODO_TRIAGE.value
    ).and_return(True).once()

    # Only the unauthorized trigger is removed up front.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-BOTH-2", add=[], remove=[JiraLabels.TODO.value]
    ).once()
    # The authorized triage-only run consumes the remaining trigger.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-BOTH-2",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.TRIAGE_ONLY.value],
        remove=[JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value],
    ).once()

    expected_task = Task.from_issue("TODO-BOTH-2", user_triggered=True, triage_only=True)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE_TODO.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_skip_issue_when_no_trigger_written_by_rh_employee(fetcher, mock_redis_context):
    """Two unauthorized triggers are both removed, and nothing is enqueued."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "TODO-BOTH-3",
            "fields": {"labels": [JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value]},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-BOTH-3", label=JiraLabels.TODO.value
    ).and_return(False).once()
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-BOTH-3", label=JiraLabels.TODO_TRIAGE.value
    ).and_return(False).once()

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-BOTH-3",
        add=[],
        remove=[JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value],
    ).once()
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_ymir_todo_clears_triage_only_marker(fetcher, mock_redis_context):
    """An explicit ymir_todo on an issue carrying a persisted triage-only marker
    runs the full pipeline and removes the marker along with the trigger."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "TODO-MARKER-1",
            "fields": {"labels": [JiraLabels.TODO.value, JiraLabels.TRIAGE_ONLY.value]},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "TODO-MARKER-1", label=JiraLabels.TODO.value
    ).and_return(True).once()

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "TODO-MARKER-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.TODO.value, JiraLabels.TRIAGE_ONLY.value],
    ).once()

    expected_task = Task.from_issue("TODO-MARKER-1", user_triggered=True, triage_only=False)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE_TODO.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_retry_needed_preserves_triage_only_marker(fetcher, mock_redis_context):
    """A crash retry of a triage-only request must not start the fix pipeline."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "RETRY-MARKER-1",
            "fields": {"labels": [JiraLabels.RETRY_NEEDED.value, JiraLabels.TRIAGE_ONLY.value]},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "RETRY-MARKER-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.TRIAGE_ONLY.value],
        remove=[JiraLabels.RETRY_NEEDED.value],
    ).once()

    expected_task = Task.from_issue("RETRY-MARKER-1", user_triggered=False, triage_only=True)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


def test_find_stale_in_flight_label_ignores_triage_only_marker(fetcher):
    """The persisted triage-only marker is intent, not an outcome — it must not
    block recovery of a stale in-flight label."""
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue, [JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.TRIAGE_ONLY.value]
    )
    assert result == JiraLabels.TRIAGE_IN_PROGRESS.value


def _changelog_response(histories, is_last_page=True):
    """Build a fake requests.get response for the paginated /changelog endpoint."""
    mock = flexmock(status_code=200)
    mock.should_receive("raise_for_status")
    mock.should_receive("json").and_return({"values": histories, "isLastPage": is_last_page})
    return mock


def _user_response(groups):
    """Build a fake requests.get response for the user-with-groups endpoint."""
    mock = flexmock(status_code=200)
    mock.should_receive("raise_for_status")
    mock.should_receive("json").and_return({"groups": {"items": [{"name": g} for g in groups]}})
    return mock


def test_label_added_by_rh_employee_true(fetcher):
    """Latest ymir_todo add was performed by a member of the Red Hat Employee group."""
    histories = [
        {
            "created": "2026-05-25T13:54:47.861+0000",
            "author": {"accountId": "rh-user-1"},
            "items": [{"field": "labels", "fromString": "", "toString": "ymir_todo"}],
        }
    ]
    flexmock(requests).should_receive("get").and_return(
        _changelog_response(histories),
        _user_response(["Red Hat Employee", "confluence-users"]),
    ).one_by_one()

    assert fetcher._label_added_by_rh_employee("RHEL-1") is True


def test_label_added_by_rh_employee_false_when_author_not_in_group(fetcher):
    """Latest ymir_todo add was performed by a user outside the Red Hat Employee group."""
    histories = [
        {
            "created": "2026-05-25T13:54:47.861+0000",
            "author": {"accountId": "external-1"},
            "items": [{"field": "labels", "fromString": "", "toString": "ymir_todo"}],
        }
    ]
    flexmock(requests).should_receive("get").and_return(
        _changelog_response(histories),
        _user_response(["confluence-users"]),
    ).one_by_one()

    assert fetcher._label_added_by_rh_employee("RHEL-2") is False


def test_label_added_by_rh_employee_picks_latest_add(fetcher):
    """If ymir_todo was added by an RH user then removed and re-added by an external
    user, the external user (latest add) wins and the helper returns False."""
    histories = [
        {
            "created": "2026-05-20T10:00:00.000+0000",
            "author": {"accountId": "rh-user-1"},
            "items": [{"field": "labels", "fromString": "", "toString": "ymir_todo"}],
        },
        {
            "created": "2026-05-21T10:00:00.000+0000",
            "author": {"accountId": "rh-user-1"},
            "items": [{"field": "labels", "fromString": "ymir_todo", "toString": ""}],
        },
        {
            "created": "2026-05-22T10:00:00.000+0000",
            "author": {"accountId": "external-1"},
            "items": [{"field": "labels", "fromString": "", "toString": "ymir_todo"}],
        },
    ]
    flexmock(requests).should_receive("get").and_return(
        _changelog_response(histories),
        _user_response(["confluence-users"]),
    ).one_by_one()

    assert fetcher._label_added_by_rh_employee("RHEL-3") is False


def test_label_added_by_rh_employee_false_when_no_add_event(fetcher):
    """No changelog entry adds ymir_todo (label predates the changelog or was
    written via a path Jira does not record): treat as non-RH-employee."""
    histories = [
        {
            "created": "2026-05-25T13:54:47.861+0000",
            "author": {"accountId": "rh-user-1"},
            "items": [{"field": "status", "fromString": "To Do", "toString": "In Progress"}],
        }
    ]
    flexmock(requests).should_receive("get").and_return(_changelog_response(histories)).once()

    assert fetcher._label_added_by_rh_employee("RHEL-4") is False


# ============================================================================
# _is_label_stale / _find_stale_in_flight_label
# ============================================================================

_STALE_UPDATED = (datetime.now(UTC) - timedelta(hours=100)).isoformat()
_FRESH_UPDATED = datetime.now(UTC).isoformat()


@pytest.mark.parametrize(
    ("updated", "expected"),
    [
        (_STALE_UPDATED, True),
        (_FRESH_UPDATED, False),
        # Real Jira format: no colon in the UTC offset.
        ("2020-01-01T00:00:00.000+0000", True),
        (None, False),  # missing field fails closed
        ("not-a-timestamp", False),  # unparseable fails closed
    ],
)
def test_is_label_stale(updated, expected):
    issue = {"fields": {"updated": updated}} if updated is not None else {"fields": {}}
    assert JiraIssueFetcher._is_label_stale(issue, threshold_hours=24) is expected


def test_is_label_stale_naive_datetime_treated_as_utc():
    """A timestamp with no timezone info is treated as UTC rather than raising."""
    naive_but_old = (datetime.now(UTC) - timedelta(hours=100)).replace(tzinfo=None).isoformat()
    issue = {"fields": {"updated": naive_but_old}}
    assert JiraIssueFetcher._is_label_stale(issue, threshold_hours=24) is True


def test_find_stale_in_flight_label_returns_label_when_alone_and_stale(fetcher):
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(issue, [JiraLabels.TRIAGE_IN_PROGRESS.value])
    assert result == JiraLabels.TRIAGE_IN_PROGRESS.value


def test_find_stale_in_flight_label_none_when_fresh(fetcher):
    issue = {"fields": {"updated": _FRESH_UPDATED}}
    result = fetcher._find_stale_in_flight_label(issue, [JiraLabels.TRIAGE_IN_PROGRESS.value])
    assert result is None


def test_find_stale_in_flight_label_none_when_no_in_flight_label(fetcher):
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(issue, [JiraLabels.RETRY_NEEDED.value])
    assert result is None


def test_find_stale_in_flight_label_none_when_terminal_label_coexists(fetcher):
    """A terminal outcome label alongside the in-flight one means it's not
    actually stuck — just not cleaned up, or the two are unrelated."""
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue, [JiraLabels.TRIAGED_BACKPORT.value, JiraLabels.BACKPORTED.value]
    )
    assert result is None


def test_find_stale_in_flight_label_ignores_retry_needed_and_todo(fetcher):
    """ymir_retry_needed / ymir_todo are trigger labels, not outcomes — their
    presence alongside a stale in-flight label doesn't block detection."""
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue,
        [JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.RETRY_NEEDED.value, JiraLabels.TODO.value],
    )
    assert result == JiraLabels.TRIAGE_IN_PROGRESS.value


def test_find_stale_in_flight_label_ignores_confidence_label(fetcher):
    """An applicability-confidence label is metadata, not a blocking outcome.

    Confidence is written before the terminal label, so a worker killed in that
    window leaves it beside ymir_triage_in_progress.
    """
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue,
        [
            JiraLabels.TRIAGE_IN_PROGRESS.value,
            JiraLabels.APPLICABILITY_CONFIDENCE_MEDIUM.value,
        ],
    )
    assert result == JiraLabels.TRIAGE_IN_PROGRESS.value


def test_find_stale_in_flight_label_ignores_confidence_during_backport(fetcher):
    """Confidence coexists with the backport handoff label for as long as the
    downstream task waits in Redis; recovery must still see the stage as stale."""
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue,
        [
            JiraLabels.TRIAGED_BACKPORT.value,
            JiraLabels.APPLICABILITY_CONFIDENCE_HIGH.value,
        ],
    )
    assert result == JiraLabels.TRIAGED_BACKPORT.value


def test_find_stale_in_flight_label_downstream_stage(fetcher):
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(issue, [JiraLabels.TRIAGED_REBUILD.value])
    assert result == JiraLabels.TRIAGED_REBUILD.value


def test_find_stale_reproducer_in_progress_despite_triage_labels(fetcher):
    """Reproducer coexists with triage outcome labels by design — those must
    not block stale recovery of ymir_reproducer_in_progress."""
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue,
        [
            JiraLabels.TRIAGED_BACKPORT.value,
            JiraLabels.REPRODUCER_IN_PROGRESS.value,
            JiraLabels.CLI_TRIAGE.value,
        ],
    )
    assert result == JiraLabels.REPRODUCER_IN_PROGRESS.value


def test_find_stale_reproducer_in_progress_blocked_by_terminal_reproducer(fetcher):
    """A terminal reproducer label alongside in-progress means the stage
    finished; do not treat the leftover in-progress marker as abandoned."""
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue,
        [
            JiraLabels.TRIAGED_REBASE.value,
            JiraLabels.REPRODUCER_IN_PROGRESS.value,
            JiraLabels.REPRODUCER_CREATED.value,
        ],
    )
    assert result is None


def test_find_stale_reproducer_in_progress_alone(fetcher):
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(issue, [JiraLabels.REPRODUCER_IN_PROGRESS.value])
    assert result == JiraLabels.REPRODUCER_IN_PROGRESS.value


def test_find_stale_reproducer_in_progress_fresh_not_recovered(fetcher):
    issue = {"fields": {"updated": _FRESH_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue,
        [JiraLabels.TRIAGED_NOT_AFFECTED.value, JiraLabels.REPRODUCER_IN_PROGRESS.value],
    )
    assert result is None


# ============================================================================
# push_issues_to_queue: stale in-flight label safety net
# ============================================================================


@pytest.mark.asyncio
async def test_push_stale_triage_in_progress_reenqueued(fetcher, mock_redis_context):
    """Stale ymir_triage_in_progress with no other Ymir label: flip to
    ymir_retry_needed, then let the existing retry machinery re-triage it
    (non-user-triggered, since the original trigger context is lost)."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "STUCK-1",
            "fields": {"labels": [JiraLabels.TRIAGE_IN_PROGRESS.value], "updated": _STALE_UPDATED},
        }
    ]

    # A reproducer task may exist for the same issue, but only an actual triage
    # task suppresses stale triage recovery.
    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value({"STUCK-REPRO"})
    )
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    # First flip: the stale-detection safety net itself.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "STUCK-1",
        add=[JiraLabels.RETRY_NEEDED.value],
        remove=[JiraLabels.TRIAGE_IN_PROGRESS.value],
    ).once()
    # Second flip: the pre-existing retry_needed handling consumes the
    # trigger it just created, same as for a maintainer-set ymir_retry_needed.
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "STUCK-1",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.RETRY_NEEDED.value],
    ).once()

    expected_task = Task.from_issue("STUCK-1", user_triggered=False)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_push_stale_triage_still_skips_when_triage_task_exists(fetcher, mock_redis_context):
    mock_redis, _ = mock_redis_context
    issues = [
        {
            "key": "STUCK-TRIAGE",
            "fields": {
                "labels": [JiraLabels.TRIAGE_IN_PROGRESS.value],
                "updated": _STALE_UPDATED,
            },
        }
    ]
    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value({"STUCK-TRIAGE"})
    )
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value({"STUCK-TRIAGE"})
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
async def test_push_stale_reproducer_in_progress_with_triage_labels_reenqueued(fetcher, mock_redis_context):
    """Stale ymir_reproducer_in_progress must recover even when triage outcome
    labels remain (parallel workflow). Flip only the reproducer in-flight
    marker to ymir_retry_needed, then re-triage."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "STUCK-REPRO",
            "fields": {
                "labels": [
                    JiraLabels.TRIAGED_BACKPORT.value,
                    JiraLabels.REPRODUCER_IN_PROGRESS.value,
                ],
                "updated": _STALE_UPDATED,
            },
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "STUCK-REPRO",
        add=[JiraLabels.RETRY_NEEDED.value],
        remove=[JiraLabels.REPRODUCER_IN_PROGRESS.value],
    ).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "STUCK-REPRO",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.RETRY_NEEDED.value],
    ).once()

    expected_task = Task.from_issue("STUCK-REPRO", user_triggered=False)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_push_stale_triaged_backport_reenqueued(fetcher, mock_redis_context):
    """Stale ymir_triaged_backport with no terminal outcome label: same
    flip-to-retry-needed recovery as the triage-stage case."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "STUCK-2",
            "fields": {"labels": [JiraLabels.TRIAGED_BACKPORT.value], "updated": _STALE_UPDATED},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "STUCK-2",
        add=[JiraLabels.RETRY_NEEDED.value],
        remove=[JiraLabels.TRIAGED_BACKPORT.value],
    ).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "STUCK-2",
        add=[JiraLabels.TRIAGE_IN_PROGRESS.value],
        remove=[JiraLabels.RETRY_NEEDED.value],
    ).once()

    expected_task = Task.from_issue("STUCK-2", user_triggered=False)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_push_stale_label_skipped_when_still_queued_in_redis(fetcher, mock_redis_context):
    """Regression test: a stale-looking in-flight label whose task is still
    genuinely queued in Redis (e.g. the SIGTERM handler already re-pushed
    it, or a downstream queue is simply backed up) must NOT be flipped to
    ymir_retry_needed and re-enqueued - doing so would bypass the
    existing_keys dedup guard and start a second, concurrent agent run on
    top of the one already queued."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "STUCK-QUEUED",
            "fields": {"labels": [JiraLabels.TRIAGED_BACKPORT.value], "updated": _STALE_UPDATED},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value({"STUCK-QUEUED"})
    )
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value({"STUCK-QUEUED"})
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_push_fresh_triage_in_progress_still_skipped(fetcher, mock_redis_context):
    """Non-stale ymir_triage_in_progress: unchanged pre-existing behavior —
    skip and don't touch Jira or Redis."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "FRESH-1",
            "fields": {"labels": [JiraLabels.TRIAGE_IN_PROGRESS.value], "updated": _FRESH_UPDATED},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_push_stale_in_progress_with_terminal_label_still_skipped(fetcher, mock_redis_context):
    """Stale ymir_triaged_rebase alongside its terminal outcome label
    (ymir_rebased) means processing actually finished — the in-flight label
    just wasn't cleaned up. Not a stuck task: leave it alone."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "DONE-1",
            "fields": {
                "labels": [JiraLabels.TRIAGED_REBASE.value, JiraLabels.REBASED.value],
                "updated": _STALE_UPDATED,
            },
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_push_stale_reenqueue_skips_when_flip_fails(fetcher, mock_redis_context):
    """If the stale-recovery flip itself raises, skip the Redis push —
    otherwise the next sweep would find no trigger label at all."""
    mock_redis, _ = mock_redis_context

    issues = [
        {
            "key": "STUCK-FAIL",
            "fields": {"labels": [JiraLabels.TRIAGE_IN_PROGRESS.value], "updated": _STALE_UPDATED},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").and_raise(
        requests.HTTPError("Jira write failed")
    ).once()
    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_push_stale_reenqueue_dry_run_skips_flip_but_still_pushes(monkeypatch, mock_env_vars):
    """DRY_RUN=true: skip both Jira label flips, but still reconstruct and
    push the task, matching the existing dry-run contract for other trigger
    paths (ymir_todo, ymir_retry_needed)."""
    monkeypatch.setenv("DRY_RUN", "true")
    fetcher = JiraIssueFetcher()

    mock_redis = flexmock()
    mock_redis.should_receive("scan_iter").and_return(_empty_async_iter())

    @asynccontextmanager
    async def mock_context_manager(*_, **__):
        yield mock_redis

    flexmock(jira_issue_fetcher_impl).should_receive("redis_client").replace_with(mock_context_manager)

    issues = [
        {
            "key": "STUCK-DRY",
            "fields": {"labels": [JiraLabels.TRIAGE_IN_PROGRESS.value], "updated": _STALE_UPDATED},
        }
    ]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()

    expected_task = Task.from_issue("STUCK-DRY", user_triggered=False)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 1


@pytest.mark.asyncio
async def test_locked_todo_leaves_label_untouched_and_skips_enqueue(fetcher, mock_redis_context):
    """ymir_todo on a locked issue is left for a later fetcher sweep."""
    mock_redis, _ = mock_redis_context
    mock_redis.should_receive("scan_iter").and_return(_lock_keys_async_iter("TODO-LOCKED")())

    issues = [{"key": "TODO-LOCKED", "fields": {"labels": [JiraLabels.TODO.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()

    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
async def test_locked_retry_needed_leaves_label_untouched_and_skips_enqueue(fetcher, mock_redis_context):
    """ymir_retry_needed on a locked issue is left untouched."""
    mock_redis, _ = mock_redis_context
    mock_redis.should_receive("scan_iter").and_return(_lock_keys_async_iter("RETRY-LOCKED")())

    issues = [{"key": "RETRY-LOCKED", "fields": {"labels": [JiraLabels.RETRY_NEEDED.value]}}]

    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()

    mock_redis.should_receive("lpush").never()

    result = await fetcher.push_issues_to_queue(issues)

    assert result == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", WORKFLOW_LOCK_PREFIXES)
async def test_active_workflow_lock_prefixes_are_discovered(fetcher, prefix):
    async def scan_iter(*, match, count):
        if match == f"{prefix}*":
            yield f"{prefix}mixed-1" if prefix != LOCK_KEY_PREFIX else f"{prefix}mixed-1".encode()

    redis_conn = flexmock()
    redis_conn.should_receive("scan_iter").replace_with(scan_iter)

    assert await fetcher._get_active_workflow_issue_keys(redis_conn) == {"MIXED-1"}


@pytest.mark.asyncio
async def test_active_workflow_lock_scan_failure_fails_closed(fetcher, mock_redis_context):
    mock_redis, _ = mock_redis_context
    mock_redis.should_receive("scan_iter").and_raise(ConnectionError("Redis unavailable"))

    issue = {"key": "SCAN-FAIL", "fields": {"labels": [JiraLabels.TODO.value]}}
    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue([issue]) is None


@pytest.mark.asyncio
async def test_run_retries_after_lock_scan_failure_and_processes_consolidation(fetcher):
    issues = [{"key": "SCAN-FAIL", "fields": {"labels": []}}]

    flexmock(fetcher).should_receive("search_issues").and_return(
        create_async_mock_return_value(issues)
    ).once()
    flexmock(fetcher).should_receive("push_issues_to_queue").with_args(
        issues, max_issues_override=None
    ).and_return(create_async_mock_return_value(None)).once()
    flexmock(fetcher).should_receive("_process_consolidation_labels").with_args(issues).and_return(
        create_async_mock_return_value(0)
    ).once()

    with pytest.raises(RuntimeError, match="Workflow lock inspection failed"):
        await fetcher.run()


def test_label_added_by_rh_employee_walks_paginated_changelog(fetcher):
    """The ymir_todo add appears on the second page; helper must paginate to find it."""
    page1 = [
        {
            "created": "2026-04-01T10:00:00.000+0000",
            "author": {"accountId": "rh-user-1"},
            "items": [{"field": "status", "fromString": "To Do", "toString": "In Progress"}],
        }
    ]
    page2 = [
        {
            "created": "2026-05-25T13:54:47.861+0000",
            "author": {"accountId": "rh-user-1"},
            "items": [{"field": "labels", "fromString": "", "toString": "ymir_todo"}],
        }
    ]
    flexmock(requests).should_receive("get").and_return(
        _changelog_response(page1, is_last_page=False),
        _changelog_response(page2, is_last_page=True),
        _user_response(["Red Hat Employee"]),
    ).one_by_one()

    assert fetcher._label_added_by_rh_employee("RHEL-LONG") is True


def _consolidation_pair(
    base_component="curl",
    next_component="curl",
    base_downstream="",
    next_downstream="",
):
    """Build a base/next issue pair eligible for label-triggered consolidation."""
    base = {
        "key": "BASE-1",
        "fields": {
            "labels": [JiraLabels.CONSOLIDATE_BASE.value],
            "components": [{"name": base_component}],
            "customfield_10669": base_downstream,
            "fixVersions": [{"name": "rhel-9.8"}],
        },
    }
    next_ = {
        "key": "NEXT-1",
        "fields": {
            "labels": [JiraLabels.CONSOLIDATE_NEXT.value],
            "components": [{"name": next_component}],
            "customfield_10669": next_downstream,
            "fixVersions": [{"name": "rhel-9.8"}],
        },
    }
    return [base, next_]


@pytest.mark.asyncio
async def test_process_consolidation_labels_submits_job_for_non_modular_pair(fetcher, mock_redis_context):
    mock_redis, _ = mock_redis_context
    issues = _consolidation_pair()

    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    flexmock(jira_issue_fetcher_impl).should_receive("submit_merge_job").with_args(
        mock_redis, "curl", "rhel-9.8.0", source_issues=["BASE-1", "NEXT-1"]
    ).and_return(create_async_mock_return_value(jira_issue_fetcher_impl.SubmitResult.SUBMITTED)).once()
    flexmock(fetcher).should_receive("_edit_jira_labels")
    flexmock(fetcher).should_receive("_post_jira_comment")

    submitted = await fetcher._process_consolidation_labels(issues)

    assert submitted == 1


@pytest.mark.asyncio
async def test_process_consolidation_labels_skips_modular_base_issue(fetcher, mock_redis_context):
    """A modular downstream component (module:stream/package) on either issue must
    block the pairing — consolidation's Copr build doesn't enable module streams."""
    _, _ = mock_redis_context
    issues = _consolidation_pair(base_downstream="postgresql:16/postgis")

    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    flexmock(jira_issue_fetcher_impl).should_receive("submit_merge_job").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    flexmock(fetcher).should_receive("_post_jira_comment").never()

    submitted = await fetcher._process_consolidation_labels(issues)

    assert submitted == 0


@pytest.mark.asyncio
async def test_process_consolidation_labels_skips_modular_next_issue(fetcher, mock_redis_context):
    _, _ = mock_redis_context
    issues = _consolidation_pair(next_downstream="postgresql:16/postgis")

    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    flexmock(jira_issue_fetcher_impl).should_receive("submit_merge_job").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    flexmock(fetcher).should_receive("_post_jira_comment").never()

    submitted = await fetcher._process_consolidation_labels(issues)

    assert submitted == 0


@pytest.mark.asyncio
async def test_get_existing_issue_keys_includes_delayed_queues(fetcher, mock_redis_context):
    """Delayed retry tasks must be visible to the duplicate/stale guard.

    A task sitting in a delayed ZSET can still be promoted later; without
    scanning the ZSETs, a stale in-progress label would make the fetcher
    enqueue a duplicate while the original task is still scheduled.
    """
    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value({"RHEL-DELAYED-1"})
    )
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value({"RHEL-DELAYED-REPRO"})
    )
    for queue in RedisQueues.all_queues() - {
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
    }:
        mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
            create_async_mock_return_value([])
        )

    result = await fetcher._get_existing_issue_keys(mock_redis)

    assert "RHEL-DELAYED-1" in result
    assert "RHEL-DELAYED-REPRO" in result


@pytest.mark.asyncio
async def test_get_queued_triage_issue_keys_excludes_reproducer_delays(fetcher, mock_redis_context):
    triage_task = Task.from_issue("RHEL-TRIAGE-DELAYED").model_dump_json()
    mock_redis, _ = mock_redis_context
    mock_redis.should_receive("eval").with_args(
        str,
        3,
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_DELAYED_QUEUE.value,
    ).and_return(create_async_mock_return_value([triage_task]))
    mock_redis.should_receive("zrange").with_args(RedisQueues.REPRODUCER_DELAYED_QUEUE.value, 0, -1).never()

    result = await fetcher._get_queued_triage_issue_keys(mock_redis)

    assert result == {"RHEL-TRIAGE-DELAYED"}


@pytest.mark.asyncio
async def test_get_existing_issue_keys_skips_invalid_delayed_metadata(fetcher, mock_redis_context):
    """Non-string delayed-task metadata is a per-item failure, not a queue abort.

    An AttributeError from ``.upper()`` used to escape the per-item handler
    and abort the scan of the remaining delayed tasks, so the valid key
    queued after the invalid one was never deduplicated.
    """
    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value(set())
    )
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value({"RHEL-AFTER-INVALID"})
    )
    for queue in RedisQueues.all_queues() - {
        RedisQueues.TRIAGE_QUEUE.value,
        RedisQueues.TRIAGE_QUEUE_TODO.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING.value,
        RedisQueues.TRIAGE_QUEUE_SUSTAINING_TODO.value,
    }:
        mock_redis.should_receive("lrange").with_args(queue, 0, -1).and_return(
            create_async_mock_return_value([])
        )

    result = await fetcher._get_existing_issue_keys(mock_redis)

    assert "RHEL-AFTER-INVALID" in result
    assert len([key for key in result if key == "RHEL-AFTER-INVALID"]) == 1


@pytest.mark.asyncio
async def test_push_issues_to_queue_skips_bucket_mismatch(fetcher, mock_redis_context, monkeypatch):
    """A sustaining deployment must not enqueue issues outside its bucket."""
    mock_redis, _ = mock_redis_context
    monkeypatch.setenv("SUSTAINING", "true")
    mock_redis.should_receive("lpush").never()

    issues = [{"key": "NEW-1", "fields": {"labels": []}}]
    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
async def test_push_issues_to_queue_accepts_matching_sustaining_bucket(
    fetcher, mock_redis_context, monkeypatch
):
    mock_redis, _ = mock_redis_context
    monkeypatch.setenv("SUSTAINING", "true")

    task = Task.from_issue("NEW-1")
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.TRIAGE_QUEUE_SUSTAINING.value, task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()

    issues = [{"key": "NEW-1", "fields": {"labels": ["sustaining"]}}]
    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set())
    )

    assert await fetcher.push_issues_to_queue(issues) == 1


# ============================================================================
# ymir_todo_reproducer trigger
# ============================================================================

_REPRODUCER_LOCK_TTL_MS = 20 * 60 * 1000


def _reproducer_issue(key, **fields):
    fields.setdefault("labels", [JiraLabels.TRIAGED_REBASE.value, JiraLabels.TODO_REPRODUCER.value])
    fields.setdefault("customfield_10669", "bind")
    return {"key": key, "fields": fields}


def _no_queued_issues(fetcher, existing=(), pending=()):
    flexmock(fetcher).should_receive("_get_existing_issue_keys").and_return(
        create_async_mock_return_value(set(existing))
    )
    flexmock(fetcher).should_receive("_get_pending_issue_keys").and_return(
        create_async_mock_return_value(set(pending))
    )


def _triage_comments(fetcher, *comments):
    """Serve ``comments`` (newest first) as the issue's Jira comments."""
    flexmock(fetcher).should_receive("_make_get_request_with_retries").with_args(
        str, params={"orderBy": "-created", "maxResults": 100}
    ).and_return({"comments": list(comments)})


def _triage_comment(result, author="test@example.com", created="2026-11-20T10:00:00.000+0000"):
    # JIRA_COMMENT_TEMPLATE (ymir.agents isn't installed in the fetcher image).
    body = (
        f"{YMIR_COMMENT_MARKER.substitute(AGENT_TYPE='Triage')}: \n\n{result}\n\n"
        "Warning: This is an AI-Generated contribution and may contain mistakes."
    )
    return {"author": {"emailAddress": author}, "body": body, "created": created}


def _as_context(issue_key, comment):
    """The triage context a ymir_todo_reproducer task gets from ``comment``: the whole comment."""
    return f"Ymir's latest triage result comment on {issue_key}:\n\n{comment['body'].strip()}"


def _backport_result(triage_summary, patch_urls=("https://github.com/org/bind/commit/abc.patch",)):
    data = BackportData(
        package="bind",
        patch_urls=list(patch_urls),
        justification="The patch fixes the parser.",
        triage_summary=triage_summary,
        jira_issue="REPRO-20",
        fix_version="rhel-9.8",
    )
    return TriageOutputSchema(resolution=Resolution.BACKPORT, data=data).format_for_comment(auto_chain=True)


def _lock_calls(mock_redis, acquired=True):
    calls = []

    async def _set(key, token, nx, px):
        calls.append(("set", key, nx, px))
        return acquired

    async def _eval(script, numkeys, key, token):
        calls.append(("release", key))
        return 1

    mock_redis.should_receive("set").replace_with(_set)
    mock_redis.should_receive("eval").replace_with(_eval)
    return calls


def test_find_stale_in_flight_label_ignores_todo_reproducer(fetcher):
    """ymir_todo_reproducer doesn't block stale in-flight label detection."""
    issue = {"fields": {"updated": _STALE_UPDATED}}
    result = fetcher._find_stale_in_flight_label(
        issue,
        [JiraLabels.TRIAGE_IN_PROGRESS.value, JiraLabels.TODO_REPRODUCER.value],
    )
    assert result == JiraLabels.TRIAGE_IN_PROGRESS.value


@pytest.mark.asyncio
async def test_push_todo_reproducer_enqueues_user_triggered_task(fetcher, mock_redis_context):
    """A trusted trigger is locked, pushed as user_triggered, and its label removed."""
    mock_redis, _ = mock_redis_context
    issues = [
        _reproducer_issue(
            "REPRO-1",
            summary="CVE-2026-0001 bind: something bad happens",
            fixVersions=[{"name": "rhel-9.8"}],
        )
    ]
    _no_queued_issues(fetcher)
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "REPRO-1", label=JiraLabels.TODO_REPRODUCER.value
    ).and_return(True).once()
    lock_calls = _lock_calls(mock_redis)
    expected_input = ReproducerInputSchema(
        jira_issue="REPRO-1",
        package="bind",
        cve_id="CVE-2026-0001",
        fix_version="rhel-9.8",
        target_branch="rhel-9.8.0",
        read_triage_from_fix_mr=True,
        run_when_disabled=True,
    )
    expected_task = Task(metadata=expected_input.model_dump(), user_triggered=True)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.REPRODUCER_QUEUE_TODO.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "REPRO-1", add=[], remove=[JiraLabels.TODO_REPRODUCER.value]
    ).once()

    assert await fetcher.push_issues_to_queue(issues) == 1
    assert lock_calls == [("set", "lock:reproducer_trigger:REPRO-1", True, _REPRODUCER_LOCK_TTL_MS)]


@pytest.mark.asyncio
async def test_push_todo_reproducer_waits_while_in_progress(fetcher, mock_redis_context):
    """The trigger waits while a run is in progress."""
    mock_redis, _ = mock_redis_context
    issues = [
        _reproducer_issue(
            "REPRO-2", labels=[JiraLabels.TODO_REPRODUCER.value, JiraLabels.TRIAGE_IN_PROGRESS.value]
        )
    ]
    _no_queued_issues(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "deployment_sustaining, issue_labels",
    [
        ("true", [JiraLabels.TODO_REPRODUCER.value]),
        ("false", [JiraLabels.TODO_REPRODUCER.value, "sustaining"]),
    ],
    ids=["sustaining-deployment", "current-deployment"],
)
async def test_push_todo_reproducer_skips_bucket_mismatch(
    fetcher, mock_redis_context, monkeypatch, deployment_sustaining, issue_labels
):
    """The other deployment's fetcher leaves the label alone for the one that owns the issue."""
    mock_redis, _ = mock_redis_context
    monkeypatch.setenv("SUSTAINING", deployment_sustaining)
    issues = [_reproducer_issue("REPRO-15", labels=issue_labels)]
    _no_queued_issues(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "is_rh_employee, fields",
    [
        (False, {}),
        (True, {"customfield_10669": None}),
        (True, {"customfield_10669": "postgresql:16/postgis"}),
        (True, {"customfield_10669": "nodejs", "summary": "CVE-2026-0002 nodejs:20/nodejs: flaw"}),
    ],
    ids=["not-rh-employee", "no-downstream-component", "modular-component", "modular-summary"],
)
async def test_push_todo_reproducer_skip_removes_label(fetcher, mock_redis_context, is_rh_employee, fields):
    """An untrusted, package-less or modular trigger is dropped without queueing."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-4", **fields)]
    _no_queued_issues(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(is_rh_employee)
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "REPRO-4", add=[], remove=[JiraLabels.TODO_REPRODUCER.value]
    ).once()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
async def test_push_todo_reproducer_dry_run_keeps_label(fetcher, mock_redis_context):
    """Under DRY_RUN a skipped trigger only logs."""
    mock_redis, _ = mock_redis_context
    fetcher.dry_run = True
    issues = [_reproducer_issue("REPRO-5", customfield_10669=None)]
    _no_queued_issues(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
async def test_push_todo_reproducer_dry_run_pushes_and_keeps_label(fetcher, mock_redis_context):
    """Under DRY_RUN the task is still pushed so the agent can be exercised."""
    mock_redis, _ = mock_redis_context
    fetcher.dry_run = True
    issues = [_reproducer_issue("REPRO-12")]
    _no_queued_issues(fetcher)
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    _lock_calls(mock_redis)
    mock_redis.should_receive("lpush").and_return(create_async_mock_return_value(1)).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()

    assert await fetcher.push_issues_to_queue(issues) == 1


@pytest.mark.asyncio
async def test_push_todo_reproducer_label_removal_failure_skips_push(fetcher, mock_redis_context):
    """A label that can't be removed queues nothing and frees the lock, or every sweep would queue a run."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-13")]
    _no_queued_issues(fetcher)
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    lock_calls = _lock_calls(mock_redis)
    flexmock(fetcher).should_receive("_edit_jira_labels").and_raise(RuntimeError("jira down")).once()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0
    assert [call[0] for call in lock_calls] == ["set", "release"], lock_calls


@pytest.mark.asyncio
async def test_push_todo_reproducer_skips_already_queued_issue(fetcher, mock_redis_context):
    """An issue already in a queue keeps its label and gets no second task."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-14")]
    _no_queued_issues(fetcher, existing={"REPRO-14"}, pending={"REPRO-14"})
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
async def test_push_todo_reproducer_redoes_errored_run(fetcher, mock_redis_context):
    """An error_list or open-ended entry is a past run, not queued work: the trigger fires."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-16")]
    _no_queued_issues(fetcher, existing={"REPRO-16"})
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    _lock_calls(mock_redis)
    mock_redis.should_receive("lpush").with_args(RedisQueues.REPRODUCER_QUEUE_TODO.value, str).and_return(
        create_async_mock_return_value(1)
    ).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").once()

    assert await fetcher.push_issues_to_queue(issues) == 1


@pytest.mark.asyncio
async def test_get_pending_issue_keys_reads_input_queues_only(fetcher, mock_redis_context):
    """Queued triage, reproducer and fix tasks count; error, open-ended and completed lists are not read."""
    mock_redis, _ = mock_redis_context
    flexmock(fetcher).should_receive("_get_queued_triage_issue_keys").and_return(
        create_async_mock_return_value({"TRIAGE-1"})
    )
    flexmock(fetcher).should_receive("_get_queued_reproducer_issue_keys").and_return(
        create_async_mock_return_value({"REPRO-1"})
    )
    backport_task = json.dumps({"metadata": {"jira_issue": "rhel-3"}, "attempts": 0})
    read = []

    async def _lrange(queue, start, end):
        read.append(queue)
        return [backport_task, "not json"] if queue == RedisQueues.BACKPORT_QUEUE_C9S.value else []

    mock_redis.should_receive("lrange").replace_with(_lrange)

    assert await fetcher._get_pending_issue_keys(mock_redis) == {"TRIAGE-1", "REPRO-1", "RHEL-3"}
    assert RedisQueues.BACKPORT_QUEUE_C9S.value in read
    assert not set(read) & RedisQueues.data_queues(), read


@pytest.mark.asyncio
async def test_push_todo_reproducer_unexpected_error_keeps_sweep_going(fetcher, mock_redis_context):
    """An unexpected error on one trigger leaves its label and doesn't stop the other issues."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-17"), _reproducer_issue("REPRO-18")]
    _no_queued_issues(fetcher)
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "REPRO-17", label=JiraLabels.TODO_REPRODUCER.value
    ).and_raise(ValueError("unexpected changelog shape"))
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "REPRO-18", label=JiraLabels.TODO_REPRODUCER.value
    ).and_return(True)
    _lock_calls(mock_redis)
    mock_redis.should_receive("lpush").and_return(create_async_mock_return_value(1)).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "REPRO-18", add=[], remove=[JiraLabels.TODO_REPRODUCER.value]
    ).once()

    assert await fetcher.push_issues_to_queue(issues) == 1


@pytest.mark.asyncio
async def test_push_todo_reproducer_transient_auth_error_keeps_label(fetcher, mock_redis_context):
    """If the author can't be checked, the trigger waits for the next sweep."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-6")]
    _no_queued_issues(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_raise(
        requests.ConnectionError("jira down")
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
async def test_push_todo_reproducer_skipped_when_locked(fetcher, mock_redis_context):
    """Only the fetcher run that takes the lock pushes; the label stays for it to remove."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-7")]
    _no_queued_issues(fetcher)
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    _lock_calls(mock_redis, acquired=False)
    mock_redis.should_receive("lpush").never()
    flexmock(fetcher).should_receive("_edit_jira_labels").never()

    assert await fetcher.push_issues_to_queue(issues) == 0


@pytest.mark.asyncio
async def test_push_todo_reproducer_push_failure_releases_lock(fetcher, mock_redis_context):
    """A failed push releases the lock; the label is already gone, as with ymir_todo."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-8")]
    _no_queued_issues(fetcher)
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    lock_calls = _lock_calls(mock_redis)

    async def _push_fails(*_args):
        raise RuntimeError("redis down")

    mock_redis.should_receive("lpush").replace_with(_push_fails)
    flexmock(fetcher).should_receive("_edit_jira_labels").once()

    assert await fetcher.push_issues_to_queue(issues) == 0
    assert lock_calls[-1] == ("release", "lock:reproducer_trigger:REPRO-8")


@pytest.mark.asyncio
async def test_push_todo_reproducer_respects_max_issues_cap(fetcher, mock_redis_context):
    """Reproducer pushes count towards the per-cycle push cap."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-9"), _reproducer_issue("REPRO-10")]
    _no_queued_issues(fetcher)
    _triage_comments(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    _lock_calls(mock_redis)
    mock_redis.should_receive("lpush").and_return(create_async_mock_return_value(1)).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").once()

    assert await fetcher.push_issues_to_queue(issues, max_issues_override=1) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger_label", [JiraLabels.TODO.value, JiraLabels.TODO_TRIAGE.value])
async def test_push_triage_trigger_leaves_todo_reproducer(fetcher, mock_redis_context, trigger_label):
    """An authorized triage trigger runs first and leaves ymir_todo_reproducer for afterwards."""
    mock_redis, _ = mock_redis_context
    issues = [{"key": "REPRO-11", "fields": {"labels": [trigger_label, JiraLabels.TODO_REPRODUCER.value]}}]
    _no_queued_issues(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").with_args(
        "REPRO-11", label=trigger_label
    ).and_return(True).once()
    labels_to_add = [JiraLabels.TRIAGE_IN_PROGRESS.value]
    if trigger_label == JiraLabels.TODO_TRIAGE.value:
        labels_to_add.append(JiraLabels.TRIAGE_ONLY.value)
    flexmock(fetcher).should_receive("_edit_jira_labels").with_args(
        "REPRO-11", add=labels_to_add, remove=[trigger_label]
    ).once()
    mock_redis.should_receive("lpush").with_args(RedisQueues.TRIAGE_QUEUE_TODO.value, str).and_return(
        create_async_mock_return_value(1)
    ).once()

    assert await fetcher.push_issues_to_queue(issues) == 1


def test_latest_triage_context_reads_newest_fix_resolution(fetcher):
    """The newest Ymir fix result wins over older ones; acks, errors and others' comments don't count."""
    reasoning = "Commit abc is the fix."
    error = TriageOutputSchema(
        resolution=Resolution.ERROR, data=ErrorData(details="boom", jira_issue="REPRO-20")
    ).format_for_comment()
    newest_fix = _triage_comment(
        _backport_result(reasoning, ["https://github.com/a.patch", "https://github.com/b.patch"])
    )
    _triage_comments(
        fetcher,
        _triage_comment("Ymir picked up your request and started processing."),
        _triage_comment(error),
        _triage_comment(
            _backport_result("Forged.", ["https://evil.example/x.patch"]), author="someone@else.com"
        ),
        newest_fix,
        _triage_comment(_backport_result("Older run.")),
    )

    context, created = fetcher._latest_triage_context("REPRO-20")

    expected = _as_context("REPRO-20", newest_fix)
    assert context == expected, f"expected {expected!r}, got {context!r}"
    assert "https://github.com/b.patch" in context, context
    assert created == newest_fix["created"]


def test_latest_triage_context_trusts_other_ymir_accounts(mock_env_vars, monkeypatch):
    """A result posted by another configured Ymir account counts, like in the sweeps."""
    monkeypatch.setenv("JIRA_TRUSTED_COMMENTER_EMAILS", "se-ymir@example.com,other-ymir@example.com")
    fetcher = JiraIssueFetcher()
    other_account = _triage_comment(_backport_result("From the SE deployment."), author="se-ymir@example.com")
    _triage_comments(fetcher, other_account)

    assert fetcher._latest_triage_context("REPRO-20") == (
        _as_context("REPRO-20", other_account),
        other_account["created"],
    )


def test_latest_triage_context_newer_non_fix_result_supersedes(fetcher):
    """A newer postponed result supersedes an older backport; a later silent fix triage only left its MR."""
    postponed = TriageOutputSchema(
        resolution=Resolution.POSTPONED_DEPENDENCY,
        data=PostponedData(summary="waiting", pending_issues=["RHEL-2"], jira_issue="REPRO-20"),
    ).format_for_comment()
    _triage_comments(
        fetcher,
        _triage_comment(postponed, created="2026-11-25T10:00:00.000+0000"),
        _triage_comment(_backport_result("Old.")),
    )

    # The postponement's time still counts: a fix MR opened before it is superseded too.
    assert fetcher._latest_triage_context("REPRO-20") == (None, "2026-11-25T10:00:00.000+0000")


def test_latest_triage_context_not_affected(fetcher):
    """A not-affected result is handed over whole."""
    not_affected = TriageOutputSchema(
        resolution=Resolution.NOT_AFFECTED,
        data=NotAffectedData(
            justification_category="Vulnerable Code not Present",
            explanation="The vulnerable parser is not built.\n\nSee the spec file.",
            jira_issue="REPRO-24",
        ),
    ).format_for_comment()
    comment = _triage_comment(not_affected)
    _triage_comments(fetcher, comment)

    context, _created = fetcher._latest_triage_context("REPRO-24")

    expected = _as_context("REPRO-24", comment)
    assert context == expected, f"expected {expected!r}, got {context!r}"


def test_latest_triage_context_rebase(fetcher):
    """A rebase result is handed over whole too."""
    rebase = TriageOutputSchema(
        resolution=Resolution.REBASE,
        data=RebaseData(
            package="bind",
            version="9.20.1",
            justification="New upstream.",
            triage_summary="Upstream 9.20.1 fixes it.",
            jira_issue="REPRO-21",
        ),
    ).format_for_comment(auto_chain=True)
    comment = _triage_comment(rebase)
    _triage_comments(fetcher, comment)

    assert fetcher._latest_triage_context("REPRO-21") == (
        _as_context("REPRO-21", comment),
        comment["created"],
    )


def test_latest_triage_context_without_triage_result(fetcher):
    """No triage result in Jira at all is None, so the reproducer reads the fix MR."""
    _triage_comments(
        fetcher,
        {"author": {"emailAddress": "test@example.com"}, "body": "Unrelated."},
        _triage_comment("Ymir picked up your request and started processing."),
    )

    assert fetcher._latest_triage_context("REPRO-22") == (None, None)


@pytest.mark.asyncio
async def test_push_todo_reproducer_carries_triage_comment_context(fetcher, mock_redis_context):
    """The pushed task carries the triage comment as triage_summary."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-20", fixVersions=[{"name": "rhel-9.8"}])]
    _no_queued_issues(fetcher)
    comment = _triage_comment(_backport_result("Commit abc is the fix."))
    _triage_comments(fetcher, comment)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    _lock_calls(mock_redis)
    expected_input = ReproducerInputSchema(
        jira_issue="REPRO-20",
        package="bind",
        triage_summary=_as_context("REPRO-20", comment),
        fix_version="rhel-9.8",
        target_branch="rhel-9.8.0",
        read_triage_from_fix_mr=True,
        triage_result_created=comment["created"],
        run_when_disabled=True,
    )
    expected_task = Task(metadata=expected_input.model_dump(), user_triggered=True)
    mock_redis.should_receive("lpush").with_args(
        RedisQueues.REPRODUCER_QUEUE_TODO.value, expected_task.to_json()
    ).and_return(create_async_mock_return_value(1)).once()
    flexmock(fetcher).should_receive("_edit_jira_labels").once()

    assert await fetcher.push_issues_to_queue(issues) == 1


@pytest.mark.asyncio
async def test_push_todo_reproducer_transient_comment_error_keeps_label(fetcher, mock_redis_context):
    """If the triage comments can't be read, the trigger waits for the next sweep."""
    mock_redis, _ = mock_redis_context
    issues = [_reproducer_issue("REPRO-23")]
    _no_queued_issues(fetcher)
    flexmock(fetcher).should_receive("_label_added_by_rh_employee").and_return(True)
    flexmock(fetcher).should_receive("_make_get_request_with_retries").and_raise(
        requests.ConnectionError("jira down")
    )
    flexmock(fetcher).should_receive("_edit_jira_labels").never()
    mock_redis.should_receive("lpush").never()

    assert await fetcher.push_issues_to_queue(issues) == 0
