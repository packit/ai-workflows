import os
import re
from datetime import UTC, datetime, timedelta
from enum import Enum
from string import Template

import aiohttp

GITHUB_API_URL = "https://api.github.com"

GITLAB_URL = "https://gitlab.com"
GITLAB_API_URL = f"{GITLAB_URL}/api/v4"
ALLOWED_GITLAB_HOSTS = frozenset(
    {
        "gitlab.com",
        "gitlab.cee.redhat.com",
        "gitlab.gnome.org",
        "gitlab.freedesktop.org",
    }
)
GITLAB_REDHAT_WEB_PREFIX = "/redhat/"
GITLAB_REDHAT_API_PREFIX = "/api/v4/projects/redhat%2F"

YMIR_USER_AGENT = "redhat-ymir-agent"
AIOHTTP_TIMEOUT = aiohttp.ClientTimeout(total=30)
# Generous cap used only by the GitHub patch-fetch tools: observed egress
# latency to api.github.com reaches ~30s in the cluster and must not fail
# otherwise-valid patch fetches. Connection establishment fails fast
# (connect=10) and transient connection failures are retried by
# aiohttp_get_with_retries.
GITHUB_AIOHTTP_TIMEOUT = aiohttp.ClientTimeout(total=120, connect=10)
# Tighter cap for the GitHub metadata tools (get_github_pull_request,
# get_github_compare): ExtractUpstreamRepositoryTool calls them through the
# MCP gateway under its own 120s overall deadline, so a 120s-per-request cap
# would let one hung request consume the entire budget. With retries
# (3 attempts + backoff) a 30s cap keeps the worst case under the deadline.
GITHUB_METADATA_AIOHTTP_TIMEOUT = aiohttp.ClientTimeout(total=30, connect=10)
AIOHTTP_RETRYABLE_STATUS_CODES = frozenset({503})
AIOHTTP_MAX_RETRIES = 3
AIOHTTP_RETRY_BACKOFF_BASE = 2
# Same policy for git subprocesses (clone/fetch): failures are retried with
# exponential backoff regardless of the error text, accepting the cost of a
# few extra attempts when the failure is permanent.
GIT_SUBPROCESS_MAX_RETRIES = 3
GIT_SUBPROCESS_RETRY_BACKOFF_BASE = 2

BREWHUB_URL = "https://brewhub.engineering.redhat.com/brewhub"
CENTOS_STREAM_KOJIHUB_URL = "https://kojihub.stream.centos.org/kojihub"

FIXED_IN_BUILD_CUSTOM_FIELD = "customfield_10578"
FIXED_IN_BUILD_JQL_FIELD = "cf[10578]"
DOWNSTREAM_COMPONENT_CUSTOM_FIELD = "customfield_10669"

JIRA_SEARCH_PATH = "rest/api/3/search/jql"

# Prefix Ymir agents put on every Jira comment; the sweep matches on it to find
# Ymir-authored comments. Single source of truth for both the producer
# (ymir.agents, which embeds it in JIRA_COMMENT_TEMPLATE) and the consumer
# (ymir.sweep, which parses it).
YMIR_COMMENT_MARKER = Template("Output from Ymir $AGENT_TYPE Agent")

# A pending issue is published as a "* <key>" bullet line, and the sweep
# comment parsers only recognize bullets forming an EXACT Jira-shaped key.
# Only entries matching this shape can therefore survive publication and
# decide any sweep behavior — padded or otherwise-malformed entries cannot.
PENDING_ISSUE_KEY_RE = re.compile(r"[A-Z]+-\d+")


def resolved_blocker_key(
    blocker_references: list[str] | None, pending_issues: list[str] | None
) -> str | None:
    """Return the blocker key a sweep resolves from freshly-published fields.

    Faithful to the round-trip the published comment goes through between
    ``PostponedData.format_for_comment()`` (the producer) and the sweep
    comment parser (the consumer): blocker references are rendered on one
    comma-joined ``*Blockers*`` line and re-split on the same commas with
    surrounding whitespace stripped, so a comma GLUED INTO a raw entry —
    e.g. ``",RHEL-123"`` — survives to the sweep as its own first token;
    resolve raw entries with the same comma split or the two sides can act
    on different trackers. The FIRST token is what the sweep acts on —
    even malformed (it then reports an error instead of looking further).
    Pending issues are rendered as bullet lines, and only entries forming
    an exact key survive the bullet regex — padded or malformed entries
    never reach a sweep, so they must never decide the guard here either.
    Blank tokens parse out of comma-split Blockers lines that start with
    (or contain only) separators, e.g. ``*Blockers*: ,RHEL-123``; they are
    treated as absent, never selected.

    This is the shared comment protocol between the triage agent (whose
    inputs are the raw model fields) and the sweeps (whose inputs come
    from parsing the published comment), so both sides always resolve the
    same tracker. It lives in ``ymir.common`` because the agent container
    images ship only ``ymir/{agents,common,tools}`` — an import from
    ``ymir.sweep`` would break the agent inside the image.
    """
    for entry in blocker_references or []:
        for token in entry.split(","):
            if token.strip():
                return token.strip()
    for entry in pending_issues or []:
        if PENDING_ISSUE_KEY_RE.fullmatch(entry):
            return entry
    return None


# Compares correctly - all our dates are tz-aware
DATETIME_MIN_UTC = datetime.min.replace(tzinfo=UTC)
# Groups within the redhat organization where we can find issues
GITLAB_GROUPS = ["rhel/rpms", "centos-stream/rpms"]
GITLAB_MR_PAGE_SIZE = 100
REPRODUCER_TEST_REPOSITORY_HOST = "gitlab.com"
# Timeout for post-push testing (e.g., CAT tests) after stage push completes
POST_PUSH_TESTING_TIMEOUT = timedelta(hours=3)
POST_PUSH_TESTING_TIMEOUT_STR = "3 hours"


def is_sustaining_deployment() -> bool:
    """Return True when this process belongs to the sustaining bucket.

    The bucket is a deployment-level property: the sustaining agent and fetcher
    deployments run with ``SUSTAINING=true``, consume their own queue family
    and mount their own Vertex credentials. Agents never decide the bucket from
    a per-issue check.
    """
    return os.getenv("SUSTAINING", "false").lower() == "true"


# Plain Jira label marking SE-owned (sustaining) issues. It is the
# authoritative bucket signal at ingestion: deployment-scoped components follow
# their own flag, while shared ones (fetchers, sweeps) use the issue label to
# keep work in the right queue family.
SUSTAINING_LABEL = "sustaining"


def is_sustaining_issue(labels: list[str] | set[str] | None) -> bool:
    """Return True when the issue carries the sustaining label."""
    return bool(labels) and SUSTAINING_LABEL in labels


class RedisQueues(Enum):
    """Constants for Redis queue names used by Ymir agents"""

    TRIAGE_QUEUE = "triage_queue"
    # Priority twin of TRIAGE_QUEUE for ymir_todo-triggered tasks. The triage
    # agent BRPOPs from [TRIAGE_QUEUE_TODO, TRIAGE_QUEUE] so Redis serves the
    # priority queue first whenever it has anything.
    TRIAGE_QUEUE_TODO = "triage_queue_todo"
    # Sustaining-bucket twin of the triage queues. A separate list family keeps
    # the two deployment pools (and their Vertex billing) from consuming each
    # other's work; the source queue itself is the bucket signal, so retries
    # replay into the same family without carrying any extra state.
    TRIAGE_QUEUE_SUSTAINING = "triage_queue_sustaining"
    TRIAGE_QUEUE_SUSTAINING_TODO = "triage_queue_sustaining_todo"
    REBASE_QUEUE_C9S = "rebase_queue_c9s"
    REBASE_QUEUE_C10S = "rebase_queue_c10s"
    BACKPORT_QUEUE_C9S = "backport_queue_c9s"
    BACKPORT_QUEUE_C10S = "backport_queue_c10s"
    # Priority twins of the downstream queues for ymir_todo-triggered tasks. Each
    # downstream agent BRPOPs from [<queue>_todo, <queue>] so Redis serves the
    # priority queue first whenever it has anything.
    REBASE_QUEUE_C9S_TODO = "rebase_queue_c9s_todo"
    REBASE_QUEUE_C10S_TODO = "rebase_queue_c10s_todo"
    BACKPORT_QUEUE_C9S_TODO = "backport_queue_c9s_todo"
    BACKPORT_QUEUE_C10S_TODO = "backport_queue_c10s_todo"
    # Sustaining-bucket twins of the downstream queues (SUSTAINING=true
    # deployments). The _todo priority twins are derived by priority_twin().
    REBASE_QUEUE_C9S_SUSTAINING = "rebase_queue_c9s_sustaining"
    REBASE_QUEUE_C10S_SUSTAINING = "rebase_queue_c10s_sustaining"
    BACKPORT_QUEUE_C9S_SUSTAINING = "backport_queue_c9s_sustaining"
    BACKPORT_QUEUE_C10S_SUSTAINING = "backport_queue_c10s_sustaining"
    REBASE_QUEUE_C9S_SUSTAINING_TODO = "rebase_queue_c9s_sustaining_todo"
    REBASE_QUEUE_C10S_SUSTAINING_TODO = "rebase_queue_c10s_sustaining_todo"
    BACKPORT_QUEUE_C9S_SUSTAINING_TODO = "backport_queue_c9s_sustaining_todo"
    BACKPORT_QUEUE_C10S_SUSTAINING_TODO = "backport_queue_c10s_sustaining_todo"
    CLARIFICATION_NEEDED_QUEUE = "clarification_needed_queue"
    ERROR_LIST = "error_list"
    OPEN_ENDED_ANALYSIS_LIST = "open_ended_analysis_list"
    COMPLETED_REBASE_LIST = "completed_rebase_list"
    COMPLETED_BACKPORT_LIST = "completed_backport_list"
    REBUILD_QUEUE_C9S = "rebuild_queue_c9s"
    REBUILD_QUEUE_C10S = "rebuild_queue_c10s"
    REBUILD_QUEUE_C9S_TODO = "rebuild_queue_c9s_todo"
    REBUILD_QUEUE_C10S_TODO = "rebuild_queue_c10s_todo"
    # Sustaining-bucket twins of the rebuild queues.
    REBUILD_QUEUE_C9S_SUSTAINING = "rebuild_queue_c9s_sustaining"
    REBUILD_QUEUE_C10S_SUSTAINING = "rebuild_queue_c10s_sustaining"
    REBUILD_QUEUE_C9S_SUSTAINING_TODO = "rebuild_queue_c9s_sustaining_todo"
    REBUILD_QUEUE_C10S_SUSTAINING_TODO = "rebuild_queue_c10s_sustaining_todo"
    COMPLETED_REBUILD_LIST = "completed_rebuild_list"
    REBASE_QUEUE = "rebase_queue"
    BACKPORT_QUEUE = "backport_queue"
    POSTPONED_LIST = "postponed_list"
    # Redis Hash for MR consolidation queue (not a list — uses hash fields
    # with at-most-one-active/one-pending semantics per package-branch pair).
    MERGE_CONSOLIDATION_QUEUE = "merge_consolidation_queue"
    # Sustaining twin of the consolidation hash, consumed by the sustaining
    # consolidation workers. Also a hash, not a list.
    MERGE_CONSOLIDATION_QUEUE_SUSTAINING = "merge_consolidation_queue_sustaining"
    REPRODUCER_QUEUE = "reproducer_queue"
    REPRODUCER_QUEUE_TODO = "reproducer_queue_todo"
    COMPLETED_REPRODUCER_LIST = "completed_reproducer_list"
    # Redis ZSETs (score = unix ready-time) for delayed agent retries.
    # Not a BRPOP list — excluded from all_queues().
    REPRODUCER_DELAYED_QUEUE = "reproducer_queue_delayed"
    TRIAGE_DELAYED_QUEUE = "triage_queue_delayed"
    TRIAGE_DELAYED_QUEUE_SUSTAINING = "triage_queue_delayed_sustaining"
    # Redis scalar counter (INCR) assigning unique, stable ids to error_list
    # entries so a specific failure can be requeued by id. Not a list/hash/zset
    # — excluded from all_queues().
    ERROR_ID_COUNTER = "error_list_id_counter"

    @classmethod
    def all_queues(cls) -> set[str]:
        """Return all Redis list queue names (excludes Hash/ZSET/counter keys)."""
        return {
            q.value
            for q in cls
            if q
            not in (
                cls.MERGE_CONSOLIDATION_QUEUE,
                cls.MERGE_CONSOLIDATION_QUEUE_SUSTAINING,
                cls.REPRODUCER_DELAYED_QUEUE,
                cls.TRIAGE_DELAYED_QUEUE,
                cls.TRIAGE_DELAYED_QUEUE_SUSTAINING,
                cls.ERROR_ID_COUNTER,
            )
        }

    @classmethod
    def input_queues(cls) -> set[str]:
        """Return input queue names that contain Task objects with metadata"""
        return {
            cls.TRIAGE_QUEUE.value,
            cls.TRIAGE_QUEUE_TODO.value,
            cls.TRIAGE_QUEUE_SUSTAINING.value,
            cls.TRIAGE_QUEUE_SUSTAINING_TODO.value,
            cls.REBASE_QUEUE_C9S.value,
            cls.REBASE_QUEUE_C10S.value,
            cls.BACKPORT_QUEUE_C9S.value,
            cls.BACKPORT_QUEUE_C10S.value,
            cls.REBUILD_QUEUE_C9S.value,
            cls.REBUILD_QUEUE_C10S.value,
            cls.REBASE_QUEUE_C9S_TODO.value,
            cls.REBASE_QUEUE_C10S_TODO.value,
            cls.BACKPORT_QUEUE_C9S_TODO.value,
            cls.BACKPORT_QUEUE_C10S_TODO.value,
            cls.REBUILD_QUEUE_C9S_TODO.value,
            cls.REBUILD_QUEUE_C10S_TODO.value,
            cls.REBASE_QUEUE_C9S_SUSTAINING.value,
            cls.REBASE_QUEUE_C10S_SUSTAINING.value,
            cls.BACKPORT_QUEUE_C9S_SUSTAINING.value,
            cls.BACKPORT_QUEUE_C10S_SUSTAINING.value,
            cls.REBUILD_QUEUE_C9S_SUSTAINING.value,
            cls.REBUILD_QUEUE_C10S_SUSTAINING.value,
            cls.REBASE_QUEUE_C9S_SUSTAINING_TODO.value,
            cls.REBASE_QUEUE_C10S_SUSTAINING_TODO.value,
            cls.BACKPORT_QUEUE_C9S_SUSTAINING_TODO.value,
            cls.BACKPORT_QUEUE_C10S_SUSTAINING_TODO.value,
            cls.REBUILD_QUEUE_C9S_SUSTAINING_TODO.value,
            cls.REBUILD_QUEUE_C10S_SUSTAINING_TODO.value,
            cls.CLARIFICATION_NEEDED_QUEUE.value,
            cls.REBASE_QUEUE.value,
            cls.BACKPORT_QUEUE.value,
            cls.REPRODUCER_QUEUE.value,
            cls.REPRODUCER_QUEUE_TODO.value,
        }

    @classmethod
    def data_queues(cls) -> set[str]:
        """Return data queue names that contain schema objects"""
        return {
            cls.ERROR_LIST.value,
            cls.OPEN_ENDED_ANALYSIS_LIST.value,
            cls.COMPLETED_REBASE_LIST.value,
            cls.COMPLETED_BACKPORT_LIST.value,
            cls.COMPLETED_REBUILD_LIST.value,
            cls.COMPLETED_REPRODUCER_LIST.value,
            cls.POSTPONED_LIST.value,
        }

    @classmethod
    def priority_twin(cls, queue: str) -> str:
        """Return the priority (_todo) twin for an input queue (ymir_todo tasks)."""
        return f"{queue}_todo"

    @classmethod
    def triage_queue(cls, user_triggered: bool = False, sustaining: bool | None = None) -> str:
        """Return this deployment's triage input queue; the priority twin if triggered."""
        if sustaining is None:
            sustaining = is_sustaining_deployment()
        base = cls.TRIAGE_QUEUE_SUSTAINING.value if sustaining else cls.TRIAGE_QUEUE.value
        return cls.priority_twin(base) if user_triggered else base

    @classmethod
    def triage_delayed_queue(cls, sustaining: bool | None = None) -> str:
        """Return this deployment's delayed (ZSET) triage retry queue."""
        if sustaining is None:
            sustaining = is_sustaining_deployment()
        return cls.TRIAGE_DELAYED_QUEUE_SUSTAINING.value if sustaining else cls.TRIAGE_DELAYED_QUEUE.value

    @classmethod
    def _select_bucket(
        cls,
        current_c9s: "RedisQueues",
        current_c10s: "RedisQueues",
        sustaining_c9s: "RedisQueues",
        sustaining_c10s: "RedisQueues",
        use_c9s: bool,
        sustaining: bool | None,
    ) -> str:
        """Return the queue for the branch family and the deployment's bucket."""
        if sustaining is None:
            sustaining = is_sustaining_deployment()
        if use_c9s:
            return sustaining_c9s.value if sustaining else current_c9s.value
        return sustaining_c10s.value if sustaining else current_c10s.value

    @classmethod
    def get_rebase_queue_for_branch(
        cls,
        target_branch: str | None,
        user_triggered: bool = False,
        sustaining: bool | None = None,
    ) -> str:
        """Return rebase queue for the branch; the priority twin if user-triggered."""
        base = cls._select_bucket(
            cls.REBASE_QUEUE_C9S,
            cls.REBASE_QUEUE_C10S,
            cls.REBASE_QUEUE_C9S_SUSTAINING,
            cls.REBASE_QUEUE_C10S_SUSTAINING,
            bool(target_branch and cls._use_c9s_branch(target_branch)),
            sustaining,
        )
        return cls.priority_twin(base) if user_triggered else base

    @classmethod
    def get_backport_queue_for_branch(
        cls,
        target_branch: str | None,
        user_triggered: bool = False,
        sustaining: bool | None = None,
    ) -> str:
        """Return backport queue for the branch; the priority twin if user-triggered."""
        base = cls._select_bucket(
            cls.BACKPORT_QUEUE_C9S,
            cls.BACKPORT_QUEUE_C10S,
            cls.BACKPORT_QUEUE_C9S_SUSTAINING,
            cls.BACKPORT_QUEUE_C10S_SUSTAINING,
            bool(target_branch and cls._use_c9s_branch(target_branch)),
            sustaining,
        )
        return cls.priority_twin(base) if user_triggered else base

    @classmethod
    def get_rebuild_queue_for_branch(
        cls,
        target_branch: str | None,
        user_triggered: bool = False,
        sustaining: bool | None = None,
    ) -> str:
        """Return rebuild queue for the branch; the priority twin if user-triggered."""
        base = cls._select_bucket(
            cls.REBUILD_QUEUE_C9S,
            cls.REBUILD_QUEUE_C10S,
            cls.REBUILD_QUEUE_C9S_SUSTAINING,
            cls.REBUILD_QUEUE_C10S_SUSTAINING,
            bool(target_branch and cls._use_c9s_branch(target_branch)),
            sustaining,
        )
        return cls.priority_twin(base) if user_triggered else base

    @classmethod
    def get_backport_queue_for_container(cls, container_version: str, sustaining: bool | None = None) -> str:
        """Return the backport input queue this agent deployment consumes."""
        return cls._select_bucket(
            cls.BACKPORT_QUEUE_C9S,
            cls.BACKPORT_QUEUE_C10S,
            cls.BACKPORT_QUEUE_C9S_SUSTAINING,
            cls.BACKPORT_QUEUE_C10S_SUSTAINING,
            container_version == "c9s",
            sustaining,
        )

    @classmethod
    def get_rebase_queue_for_container(cls, container_version: str, sustaining: bool | None = None) -> str:
        """Return the rebase input queue this agent deployment consumes."""
        return cls._select_bucket(
            cls.REBASE_QUEUE_C9S,
            cls.REBASE_QUEUE_C10S,
            cls.REBASE_QUEUE_C9S_SUSTAINING,
            cls.REBASE_QUEUE_C10S_SUSTAINING,
            container_version == "c9s",
            sustaining,
        )

    @classmethod
    def get_rebuild_queue_for_container(cls, container_version: str, sustaining: bool | None = None) -> str:
        """Return the rebuild input queue this agent deployment consumes."""
        return cls._select_bucket(
            cls.REBUILD_QUEUE_C9S,
            cls.REBUILD_QUEUE_C10S,
            cls.REBUILD_QUEUE_C9S_SUSTAINING,
            cls.REBUILD_QUEUE_C10S_SUSTAINING,
            container_version == "c9s",
            sustaining,
        )

    @classmethod
    def get_reproducer_queue(cls, user_triggered: bool = False) -> str:
        """Return reproducer queue; the priority twin if user-triggered."""
        return cls.REPRODUCER_QUEUE_TODO.value if user_triggered else cls.REPRODUCER_QUEUE.value

    @classmethod
    def _use_c9s_branch(cls, branch: str) -> bool:
        """Check if branch should use c9s container"""
        branch_lower = branch.lower()
        # use c9s for both RHEL 8 and 9
        return any(pattern in branch_lower for pattern in ["rhel-9", "c9s", "rhel-8", "c8s"])


class JiraLabels(Enum):
    """Constants for Jira labels used by Ymir agents"""

    NEEDS_ATTENTION = "ymir_needs_attention"
    TRIAGED = "ymir_triaged"
    TRIAGE_IN_PROGRESS = "ymir_triage_in_progress"
    TRIAGED_BACKPORT = "ymir_triaged_backport"
    TRIAGED_REBASE = "ymir_triaged_rebase"

    TRIAGED_REBUILD = "ymir_triaged_rebuild"

    APPLICABILITY_CONFIDENCE_LOW = "ymir_applicability_confidence_low"
    APPLICABILITY_CONFIDENCE_MEDIUM = "ymir_applicability_confidence_medium"
    APPLICABILITY_CONFIDENCE_HIGH = "ymir_applicability_confidence_high"

    # Terminal triage decisions for packages configured with
    # `auto_processing.mode: triage_only`. Unlike the labels above, these do
    # not imply a queued downstream task, so they are NOT in-flight labels.
    # A maintainer adds `ymir_todo` to run the fix pipeline.
    TRIAGED_DEFERRED_BACKPORT = "ymir_triaged_deferred_backport"
    TRIAGED_DEFERRED_REBASE = "ymir_triaged_deferred_rebase"
    TRIAGED_DEFERRED_REBUILD = "ymir_triaged_deferred_rebuild"

    # Applied when package maintainers must create a missing internal
    # z-stream branch before Ymir can continue processing the issue.
    MANUAL_BRANCH_NEEDED = "ymir_manual_branch_needed"

    REBASED = "ymir_rebased"
    BACKPORTED = "ymir_backported"
    REBUILT = "ymir_rebuilt"
    MERGED = "ymir_merged"

    REBASE_ERRORED = "ymir_rebase_errored"
    BACKPORT_ERRORED = "ymir_backport_errored"
    REBUILD_ERRORED = "ymir_rebuild_errored"
    TRIAGE_ERRORED = "ymir_triage_errored"

    REBASE_FAILED = "ymir_rebase_failed"
    BACKPORT_FAILED = "ymir_backport_failed"
    REBUILD_FAILED = "ymir_rebuild_failed"
    REPRODUCER_IN_PROGRESS = "ymir_reproducer_in_progress"
    REPRODUCER_CREATED = "ymir_reproducer_created"
    REPRODUCER_FAILED = "ymir_reproducer_failed"
    REPRODUCER_ERRORED = "ymir_reproducer_errored"
    REPRODUCER_NOT_REPRODUCIBLE = "ymir_reproducer_not_reproducible"
    REPRODUCER_ALREADY_EXISTS = "ymir_reproducer_already_exists"

    # Deprecated general postponed label,
    # replaced by labels with reason for postponement
    TRIAGED_POSTPONED = "ymir_triaged_postponed"

    # Reasons for postponing implementation
    YMIR_POSTPONED_DEPENDENCY = "ymir_postponed_dependency"
    YMIR_POSTPONED_Y_STREAM = "ymir_postponed_y_stream"
    YMIR_POSTPONED_NO_PATCH = "ymir_postponed_no_patch"
    YMIR_POSTPONED_PR_PENDING = "ymir_postponed_pr_pending"

    TRIAGED_NOT_AFFECTED = "ymir_triaged_not_affected"
    TRIAGED_ALREADY_FIXED = "ymir_triaged_already_fixed"
    TRIAGED_NOT_DIRECTLY_VULNERABLE = "ymir_triaged_not_directly_vulnerable"

    RETRY_NEEDED = "ymir_retry_needed"

    MR_CLOSED = "ymir_mr_closed"

    MR_CONSOLIDATED = "ymir_consolidated"

    CONSOLIDATE_BASE = "ymir_consolidate_base"
    CONSOLIDATE_NEXT = "ymir_consolidate_next"

    # Applied by the CLI when a developer triggers triage manually.
    CLI_TRIAGE = "ymir_cli_triage"

    # Sibling consolidation labels
    REBASE_SIBLING = "ymir_rebase_sibling"  # Marks sibling queued for triage
    WAITING_FOR_SIBLINGS = "ymir_rebase_waiting_for_siblings"  # Primary waiting for siblings to triage

    # Maintainer-facing trigger: when a Red Hat Employee adds this label to a CVE
    # issue, the fetcher enqueues it for an e2e run and swaps the label for
    # TRIAGE_IN_PROGRESS on enqueue.
    TODO = "ymir_todo"

    # Per-issue counterpart of TODO: run triage only and defer the fix, even when
    # the package's ymir.yaml does not set auto_processing.mode: triage_only.
    # Adding TODO later runs the full pipeline.
    TODO_TRIAGE = "ymir_todo_triage"

    # Persisted intent marker for a per-issue triage-only request. Set when
    # TODO_TRIAGE is consumed and kept across automatic re-entry (sweep
    # re-queue, crash retry) so a postponement or a lost task does not silently
    # start the fix pipeline. The fetcher removes it when it consumes TODO,
    # which is the explicit request for the full pipeline.
    TRIAGE_ONLY = "ymir_triage_only"

    # When issue has been postponed too many times it must be marked as abandoned
    ABANDONED = "ymir_abandoned"

    @classmethod
    def all_labels(cls) -> set[str]:
        """Return all Ymir labels for cleanup operations"""
        return {label.value for label in cls}

    @classmethod
    def deferred_triage_labels(cls) -> set[str]:
        """Return the terminal labels used when triage-only mode defers the fix."""
        return {
            cls.TRIAGED_DEFERRED_BACKPORT.value,
            cls.TRIAGED_DEFERRED_REBASE.value,
            cls.TRIAGED_DEFERRED_REBUILD.value,
        }

    @classmethod
    def postponement_labels(cls) -> set[str]:
        """Return all postponement labels"""
        return {
            cls.YMIR_POSTPONED_DEPENDENCY.value,
            cls.YMIR_POSTPONED_Y_STREAM.value,
            cls.YMIR_POSTPONED_NO_PATCH.value,
            cls.YMIR_POSTPONED_PR_PENDING.value,
        }
