import asyncio
import base64
import contextlib
import inspect
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, TypeVar

import redis.asyncio as redis

from ymir.common.logging_setup import current_jira_issue, flush_task_logs

logger = logging.getLogger(__name__)
task_loop_logger = logging.getLogger("agent.task_loop")

T = TypeVar("T")

SA_TOKEN_PATH = Path("/var/run/secrets/kubernetes.io/serviceaccount/token")
"""Where Kubernetes projects the automounted ServiceAccount token into a pod."""


def verify_no_sa_token(token_path: Path = SA_TOKEN_PATH) -> None:
    """Fail fast when a ServiceAccount token is mounted despite the manifests.

    The agent pods run model-driven code over untrusted content, so their
    Deployments set ``automountServiceAccountToken: false``. This startup
    check is a runtime backstop against manifest or RBAC drift handing
    such a pod an in-cluster identity anyway.
    """
    if token_path.exists():
        print(
            f"ERROR: an automounted ServiceAccount token is present at {token_path}\n"
            "This process runs model-driven code over untrusted content and must\n"
            "not hold a Kubernetes cluster identity. Fix the Deployment's\n"
            "automountServiceAccountToken (set it to false) or investigate how\n"
            "this pod ended up with a token.",
            file=sys.stderr,
        )
        sys.exit(1)


async def fix_await(v: T | Awaitable[T]) -> T:
    """
    Work around typing problems in the asyncio redis client.

    Typing for the asyncio redis client is messed up, and functions
    return `T | Awaitable[T]` instead of `T`. This function
    fixes the type error by either awaiting, if the value is awaitable
    or returning it immediately.

    For a proper fix, see: https://github.com/redis/redis-py/pull/3619

    Usage: `await fix_await(redis.get("key"))`
    """
    if inspect.isawaitable(v):
        return await v
    return v


@asynccontextmanager
async def redis_client(
    redis_url: str,
    socket_timeout: float | None = None,
) -> AsyncGenerator[redis.Redis]:
    """
    Create a Redis client with proper connection management.

    Args:
        redis_url: Redis connection URL (e.g., redis://localhost:6379/0)
        socket_timeout: Optional Redis socket timeout in seconds.

    Yields:
        redis.Redis: Connected Redis client

    Example:
        async with redis_client("redis://localhost:6379/0") as client:
            await client.ping()
    """
    ssl_kwargs = {}
    if redis_url.startswith("rediss://"):
        ca_path = os.environ.get("REDIS_TLS_CA_CERT_FILE", "/etc/pki/service-ca/service-ca.crt")
        if os.path.isfile(ca_path):
            ssl_kwargs["ssl_ca_certs"] = ca_path
        else:
            logger.warning("Redis TLS CA bundle %s not found; falling back to system trust store", ca_path)
    client = redis.Redis.from_url(redis_url, socket_timeout=socket_timeout, **ssl_kwargs)
    try:
        await client.ping()
        logger.debug("Connected to Redis")
        yield client
    finally:
        await client.aclose()
        logger.debug("Disconnected from Redis")


async def _race_shutdown(
    coro: Coroutine,
    shutdown_event: asyncio.Event,
    *,
    cancel_on_shutdown: bool,
) -> tuple[bool, object, asyncio.Task | None]:
    """Race `coro` against `shutdown_event`.

    `cancel_on_shutdown` controls what happens to `coro` when shutdown
    wins: pure in-process awaitables (`Semaphore.acquire`, `Event.wait`)
    are safe to cancel-and-await immediately. Live I/O (a Redis BRPOP or a
    custom `poll_fn`) is not: redis-py never disconnects/resets a
    connection on `CancelledError`, it just returns it to the pool as-is
    in a `finally`. Cancelling mid-read risks a stale response sitting on
    that connection, which the next command drawn from the pool (e.g. our
    own re-push RPUSH calls on shutdown) could read instead of its own.
    So for live I/O, `coro` is left running and handed back to the caller
    as `work_task` instead: if it eventually returns a real task (rather
    than timing out with `None`), the caller must still account for it
    (e.g. re-push it) rather than silently letting the result vanish.

    Args:
        coro: Operation to race against the shutdown signal.
        shutdown_event: Event that requests the loop to stop.
        cancel_on_shutdown: Cancel and await ``coro`` when shutdown wins;
            otherwise return its still-running task to the caller.

    Returns:
        ``(True, result, None)`` if ``coro`` finishes first. If shutdown
        wins, ``(False, None, None)`` when cancellation is requested, or
        ``(False, None, work_task)`` when the caller must resolve it.
    """
    work_task = asyncio.create_task(coro)
    stop_task = asyncio.create_task(shutdown_event.wait())
    try:
        done, _ = await asyncio.wait({work_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
    except asyncio.CancelledError:
        work_task.cancel()
        stop_task.cancel()
        raise

    if stop_task in done and work_task not in done:
        if cancel_on_shutdown:
            work_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await work_task
            return False, None, None
        return False, None, work_task

    with contextlib.suppress(asyncio.CancelledError):
        stop_task.cancel()
        await stop_task
    return True, work_task.result(), None


def install_shutdown_handler(
    loop: asyncio.AbstractEventLoop,
    shutdown_event: asyncio.Event,
) -> None:
    """Install SIGTERM/SIGINT handlers that set `shutdown_event`.

    Setting an Event (rather than cancelling a task directly) means the
    handler is safe no matter what the process is doing at signal time —
    it doesn't interrupt arbitrary awaits outside `run_task_loop`, it just
    asks the task loop to start winding down at its next checkpoint.
    """
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, shutdown_event.set)


async def run_task_loop(
    redis_conn: redis.Redis,
    queues: list[str],
    process_fn: Callable[[bytes], Coroutine],
    max_concurrent: int = 1,
    poll_timeout: int = 5,
    poll_fn: Callable[[], Coroutine] | None = None,
    shutdown_event: asyncio.Event | None = None,
    recovery_fn: Callable[[bytes], Coroutine] | None = None,
    idle_sleep: float | None = None,
) -> None:
    """Run a concurrent task loop that pops tasks from Redis queues.

    Acquires a semaphore slot before popping to ensure we never hold more
    tasks in memory than we can process, preventing task loss on crash.

    On `shutdown_event`, stops pulling new tasks, cancels whatever is
    still in flight, and re-pushes their original payloads back to the
    queues they came from via RPUSH (tail — next to be popped by BRPOP), or
    invokes `recovery_fn` for custom pollers. There's no grace period for
    that:
    task processing runs for minutes (sometimes hours, e.g. build
    polling), so waiting for in-flight work to finish naturally would
    rarely succeed and just delays recovery. A custom `recovery_fn` owns
    durable recovery for hash-backed or otherwise non-list queues.

    A poll (BRPOP or `poll_fn`) already in flight when shutdown fires is
    a different story: it's abandoned rather than cancelled (see
    `_race_shutdown`'s docstring), but it's bounded by `poll_timeout` and
    can still return a real task once it resolves. That result is waited
    for and re-pushed too, so a task isn't silently consumed from Redis
    and dropped just because it arrived a moment after shutdown.

    When a custom ``poll_fn`` returns None (idle), the loop sleeps before polling
    again so a non-blocking poller cannot busy-spin. The sleep defaults to
    ``poll_timeout``; pass ``idle_sleep=0`` for pollers that already block for
    the timeout (e.g. an internal BRPOP) so idle latency is not doubled.

    Args:
        redis_conn: Redis connection used to pop and recover list tasks.
        queues: List keys passed to BRPOP when ``poll_fn`` is absent.
        process_fn: Coroutine function that processes one payload.
        max_concurrent: Maximum number of tasks being processed at once.
        poll_timeout: BRPOP timeout in seconds; also bounds the idle wait
            after an empty custom poll.
        poll_fn: Optional poller returning ``(queue, payload)``, a payload
            when ``recovery_fn`` is set, or ``None`` when idle.
        shutdown_event: Optional event to stop polling and recover work.
        recovery_fn: Optional coroutine that recovers payloads consumed by
            a custom poller instead of pushing them back to a Redis list.
        idle_sleep: Idle sleep override for non-blocking custom pollers.

    Raises:
        ValueError: ``max_concurrent`` is less than one, or a custom poller
            returns only a payload without ``recovery_fn``.
    """
    if max_concurrent < 1:
        raise ValueError("max_concurrent must be at least 1")

    shutdown_event = shutdown_event or asyncio.Event()
    sem = asyncio.Semaphore(max_concurrent)
    active: dict[asyncio.Task, tuple[bytes, bytes]] = {}

    label = "custom poller" if poll_fn else str(queues)
    task_loop_logger.info(
        "Task loop started: listening on %s, max_concurrent=%d",
        label,
        max_concurrent,
    )

    async def _run(payload: bytes) -> None:
        try:
            await process_fn(payload)
        except Exception:
            logger.exception("Unhandled exception in task processing")
        finally:
            try:
                if issue := current_jira_issue.get():
                    current_jira_issue.set(None)
                    flush_task_logs(issue)
            except Exception:
                logger.exception("Unhandled exception during log flushing")
            sem.release()

    async def _default_poll() -> tuple[bytes, bytes] | None:
        # Already (queue_name, payload) or None; both come back as raw
        # bytes since the client doesn't set decode_responses.
        return await fix_await(redis_conn.brpop(queues, timeout=poll_timeout))

    actual_poll = poll_fn or _default_poll
    orphan_poll_task: asyncio.Task | None = None

    while not shutdown_event.is_set():
        # Race the semaphore acquire against shutdown too — not just the
        # poll. Without this, once all `max_concurrent` slots are held by
        # genuinely long-running tasks (the exact scenario this exists
        # for — e.g. build-polling that can run for hours), `sem.acquire()`
        # would block forever waiting for a slot that never frees up
        # naturally, and the loop would never reach the shutdown check at
        # all: SIGTERM would fire and nothing would happen.
        acquired, _, _ = await _race_shutdown(sem.acquire(), shutdown_event, cancel_on_shutdown=True)
        if not acquired:
            break
        if shutdown_event.is_set():
            sem.release()
            break

        # Race the poll against shutdown so we don't block on BRPOP (or a
        # custom poll_fn) after shutdown has been requested. Live I/O, so
        # cancel_on_shutdown=False — see _race_shutdown's docstring for
        # why cancelling a live Redis call mid-flight is unsafe. If
        # shutdown wins, the poll is still running; hang onto it so it
        # can be resolved (and re-pushed if it returns a task) below.
        got_result, result, orphan_poll_task = await _race_shutdown(
            actual_poll(), shutdown_event, cancel_on_shutdown=False
        )
        if not got_result:
            sem.release()
            break

        if result is None:
            sem.release()
            if poll_fn and idle_sleep != 0:
                sleep = poll_timeout if idle_sleep is None else idle_sleep
                # Race the idle-sleep against shutdown too, so a custom
                # poll_fn doesn't add extra shutdown latency on top of
                # everything else.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(shutdown_event.wait(), timeout=sleep)
            continue

        task_loop_logger.info("Received task from queue.")

        if isinstance(result, tuple):
            source_queue, payload = result
        else:
            if recovery_fn is None:
                raise ValueError("payload-only pollers require recovery_fn")
            # Custom pollers may return only the payload when recovery_fn
            # owns shutdown handling and there is no source list to requeue.
            source_queue, payload = b"", result
        t = asyncio.create_task(_run(payload))
        active[t] = (source_queue, payload)
        t.add_done_callback(lambda _t: active.pop(_t, None))

    if active:
        # Snapshot BEFORE cancelling: the done-callback above pops entries
        # out of `active` as each task transitions to done, which happens
        # *during* the gather below. Iterating `active` after the gather
        # would see an already-emptied dict and silently re-push nothing.
        # Filter out tasks that are already done() — done-callbacks run via
        # call_soon, so a completed task can still be in `active` briefly;
        # re-pushing it would duplicate work that already ran.
        to_repush = [(t, meta) for t, meta in active.items() if not t.done()]
        task_loop_logger.info(
            "Shutting down: cancelling %d active task(s) and re-pushing to Redis",
            len(to_repush),
        )
        for t, _ in to_repush:
            t.cancel()
        await asyncio.gather(*(t for t, _ in to_repush), return_exceptions=True)

        if recovery_fn is not None:
            for _t, (_, payload) in to_repush:
                try:
                    await recovery_fn(payload)
                    task_loop_logger.info("Recovered task through custom shutdown callback")
                except Exception:
                    task_loop_logger.exception("Failed to recover task through custom shutdown callback")
        else:
            for _t, (source_queue, payload) in to_repush:
                try:
                    await fix_await(redis_conn.rpush(source_queue, payload))
                    task_loop_logger.info("Re-pushed task to %s on shutdown", source_queue)
                except Exception:
                    task_loop_logger.exception("Failed to re-push task to %s on shutdown", source_queue)

    if orphan_poll_task is not None:
        # Bounded by poll_timeout (BRPOP's own timeout, or a well-behaved
        # poll_fn) — not an indefinite wait, so this doesn't reintroduce a
        # grace period for task processing. Must be resolved here, before
        # returning, rather than left for the event loop to clean up on
        # its own: otherwise a task it pops from Redis after we've already
        # returned is consumed and dropped with nothing to re-push it.
        task_loop_logger.info(
            "Shutting down: waiting on in-flight poll (bounded by poll_timeout=%ds)",
            poll_timeout,
        )
        try:
            orphan_result = await orphan_poll_task
            if orphan_result is not None:
                if isinstance(orphan_result, tuple):
                    source_queue, payload = orphan_result
                else:
                    if recovery_fn is None:
                        raise ValueError("payload-only pollers require recovery_fn")
                    source_queue, payload = b"", orphan_result
                if recovery_fn is not None:
                    await recovery_fn(payload)
                    task_loop_logger.info("Recovered orphaned poll result through custom callback")
                else:
                    await fix_await(redis_conn.rpush(source_queue, payload))
                    task_loop_logger.info("Re-pushed orphaned poll result to %s on shutdown", source_queue)
        except Exception:
            logger.exception("Failed to resolve or re-push orphaned poll task after shutdown")


def get_jira_auth_headers() -> dict[str, str]:
    """Build Jira API authentication headers.

    Uses Basic Auth (email + API token) for Atlassian Cloud.
    Reads JIRA_EMAIL and JIRA_TOKEN from environment variables.
    """
    jira_email = os.environ["JIRA_EMAIL"]
    jira_token = os.environ["JIRA_TOKEN"]
    credentials = base64.b64encode(f"{jira_email}:{jira_token}".encode()).decode()
    return {
        "Authorization": f"Basic {credentials}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


CS_BRANCH_PATTERN = re.compile(r"^c\d+s$")

DistGitNamespace = Literal["rhel", "centos-stream"]


def is_cs_branch(dist_git_branch: str) -> bool:
    """Return whether a branch is named ``c<major>s`` (CentOS Stream)."""
    return CS_BRANCH_PATTERN.match(dist_git_branch) is not None


def is_modular_branch(dist_git_branch: str) -> bool:
    """Return True for modular stream branches (``stream-<module>-<stream>-rhel-…``)."""
    return dist_git_branch.startswith("stream-")


def resolve_dist_git_namespace(
    dist_git_branch: str, dist_git_namespace: str | None = None
) -> DistGitNamespace:
    """Resolve GitLab rpms namespace for a dist-git branch.

    When *dist_git_namespace* is explicitly ``rhel`` or ``centos-stream`` (e.g.
    for modular packages whose branch name exists in both forges), that value
    wins. Otherwise fall back to the legacy ``is_cs_branch`` heuristic.
    """
    if dist_git_namespace in ("rhel", "centos-stream"):
        return dist_git_namespace  # type: ignore[return-value]
    return "centos-stream" if is_cs_branch(dist_git_branch) else "rhel"


def find_spec(directory: Path, package: str) -> str:
    """Return the spec filename for *package* inside *directory*.

    RHEL and Fedora dist-git repos contain exactly one spec file whose name
    matches the RPM ``Name`` tag, not necessarily the repo/directory name
    (e.g. the ``openexr`` repo ships ``OpenEXR.spec``).

    Mirrors the discovery logic of rpkg's ``Commands.load_spec()``: prefer
    ``<package>.spec`` when it exists (the common case), otherwise fall back
    to the single ``.spec`` file present in the directory.
    """
    canonical = f"{package}.spec"
    if (directory / canonical).is_file():
        return canonical
    specs = [f for f in os.listdir(directory) if f.endswith(".spec") and not f.startswith(".")]
    if len(specs) == 1:
        logger.info("Spec file %s does not match package name %r, using %s", specs[0], package, specs[0])
        return specs[0]
    if not specs:
        raise FileNotFoundError(f"No .spec file found in {directory}")
    raise FileNotFoundError(f"Multiple .spec files found in {directory}: {specs}")


class KerberosError(Exception):
    pass


def parse_klist_principals(output: str) -> list[str]:
    """Return principal-looking first fields from ``klist -l`` lines.

    Lines containing the literal ``Expired`` are skipped. Ticket expiry
    is not otherwise parsed or checked.
    """
    return [
        parts[0]
        for line in output.splitlines()
        if "Expired" not in line
        for parts in (line.split(),)
        if len(parts) >= 1 and "@" in parts[0]
    ]


async def extract_principal(keytab_file: str) -> str:
    """
    Extracts principal from the specified keytab file. Assumes that there is
    a single principal in the keytab.

    Args:
        keytab_file: Path to a keytab file.

    Returns:
        Extracted principal.
    """
    proc = await asyncio.create_subprocess_exec(
        "klist",
        "-k",
        "-K",
        "-e",
        keytab_file,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode:
        logger.error("klist command failed:\nstdout: %s\nstderr: %s", stdout.decode(), stderr.decode())
        raise KerberosError("klist command failed")
    key_pattern = re.compile(r"^\s*(\d+)\s+(\S+)\s+\((\S+)\)\s+\((\S+)\)$")
    for line in stdout.decode().splitlines():
        if not (match := key_pattern.match(line)):
            continue
        # just return the principal associated with the first key
        return match.group(2)
    raise KerberosError("No valid key found in the keytab file")


async def init_kerberos_ticket() -> str:
    """
    Initializes Kerberos ticket unless it's already present in a credentials cache.
    On success, returns the associated principal. Raises an exception if a ticket
    cannot be initialized or found.
    """
    keytab_principal = None
    keytab_file = os.getenv("KEYTAB_FILE")
    if keytab_file is not None:
        keytab_principal = await extract_principal(keytab_file)
        if not keytab_principal:
            raise KerberosError("Failed to extract principal from keytab file")

    # klist exits with a status of 1 if no credentials cache is found
    proc = await asyncio.create_subprocess_exec(
        "klist",
        "-l",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()

    klist_error = None
    if proc.returncode:
        klist_error = (
            f"klist exited with {proc.returncode}:\n"
            f"stdout: {stdout.decode(errors='replace')}\n"
            f"stderr: {stderr.decode(errors='replace')}"
        )
        principals = []
    else:
        principals = parse_klist_principals(stdout.decode())

    if keytab_file and keytab_principal:
        if keytab_principal in principals:
            logger.info("Using existing ticket for keytab principal %s", keytab_principal)
            return keytab_principal

        env = os.environ.copy()
        env.update({"KRB5_TRACE": "/dev/stdout"})
        proc = await asyncio.create_subprocess_exec(
            "kinit",
            "-k",
            "-t",
            keytab_file,
            keytab_principal,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode:
            logger.error("kinit command failed:\nstdout: %s\nstderr: %s", stdout.decode(), stderr.decode())
            raise KerberosError("kinit command failed")
        logger.info("Initialized Kerberos ticket for %s", keytab_principal)
        return keytab_principal

    if principals:
        logger.info("Using existing ticket for %s", principals[0])
        return principals[0]
    msg = "No valid Kerberos ticket found and KEYTAB_FILE is not set"
    if klist_error:
        msg += f"\n{klist_error}"
    raise KerberosError(msg)


async def run_subprocess(
    cmd: str | list[str],
    shell: bool = False,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[int, str | None, str | None]:
    """Run a command and return its exit code and decoded output streams.

    A string command is split with ``shlex`` for direct execution; a list
    command is joined for shell execution. ``env`` adds to the process
    environment. Empty output streams are returned as ``None``. The child
    is killed and awaited if communication is interrupted.

    Args:
        cmd: Command string or argument list to execute.
        shell: Run through a shell when true; execute directly otherwise.
        cwd: Optional working directory for the child process.
        env: Environment variables to add to or override in the child.

    Returns:
        The exit code, decoded stdout, and decoded stderr. An empty output
        stream is represented by ``None``.
    """
    kwargs = {
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if cwd is not None:
        kwargs["cwd"] = cwd
    if env is not None:
        kwargs["env"] = os.environ.copy()
        kwargs["env"].update(env)
    if shell:
        if not isinstance(cmd, str):
            cmd = shlex.join(cmd)
        proc = await asyncio.create_subprocess_shell(cmd, **kwargs)
    else:
        if isinstance(cmd, str):
            cmd = shlex.split(cmd)
        proc = await asyncio.create_subprocess_exec(cmd[0], *cmd[1:], **kwargs)
    try:
        stdout, stderr = await proc.communicate()
    except BaseException:
        proc.kill()
        await proc.wait()
        raise
    return (
        proc.returncode,
        stdout.decode() if stdout else None,
        stderr.decode() if stderr else None,
    )


async def check_subprocess(
    cmd: str | list[str],
    shell: bool = False,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> tuple[str | None, str | None]:
    """Run a command and return its output, raising on a nonzero exit code.

    Args:
        cmd: Command string or argument list to execute.
        shell: Run through a shell when true; execute directly otherwise.
        cwd: Optional working directory for the child process.
        env: Environment variables to add to or override in the child.

    Returns:
        Decoded stdout and stderr, with ``None`` for empty streams.

    Raises:
        subprocess.CalledProcessError: The command exits with a nonzero code.
    """
    exit_code, stdout, stderr = await run_subprocess(cmd, shell, cwd, env)
    if exit_code:
        logger.error(
            "Command %s failed with exit code %d\nstdout: %s\nstderr: %s",
            cmd,
            exit_code,
            stdout,
            stderr,
        )
        raise subprocess.CalledProcessError(exit_code, cmd, stdout, stderr)
    return stdout, stderr
