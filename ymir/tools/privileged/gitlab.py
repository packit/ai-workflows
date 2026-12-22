import asyncio
import base64
import json
import logging
import os
import random
import re
import shutil
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp
import gitlab
import requests
from beeai_framework.context import RunContext
from beeai_framework.emitter import Emitter
from beeai_framework.tools import (
    JSONToolOutput,
    StringToolOutput,
    ToolError,
    ToolRunOptions,
)
from mcp.server.lowlevel.server import request_ctx
from ogr.exceptions import GitlabAPIException, OgrException
from ogr.factory import get_project
from ogr.services.gitlab.project import GitlabProject
from ogr.services.gitlab.pull_request import GitlabPullRequest
from pydantic import BaseModel, Field

from ymir.common.base_utils import run_subprocess
from ymir.common.constants import (
    AIOHTTP_TIMEOUT,
    GIT_SUBPROCESS_MAX_RETRIES,
    GIT_SUBPROCESS_RETRY_BACKOFF_BASE,
    GITLAB_MR_PAGE_SIZE,
)
from ymir.common.gitlab_api import gitlab_headers, is_private_gitlab, search_gitlab_project_mrs
from ymir.common.http_utils import aiohttp_get_with_retries
from ymir.common.models import (
    CommentReply,
    FailedPipelineJob,
    MergeRequestComment,
    MergeRequestDetails,
    MergeRequestDiscussion,
    OpenMergeRequestResult,
)
from ymir.common.validators import AbsolutePath
from ymir.tools.base import CloneableTool as Tool
from ymir.tools.base import make_additional_context, tool_error_context
from ymir.tools.errors import ToolErrorWithContext
from ymir.tools.gateway_utils import redact_credentials
from ymir.tools.privileged.utils import clean_stale_repositories, sanitize_url
from ymir.tools.unprivileged.mr_testing import extract_tf_request_from_job_trace

logger = logging.getLogger(__name__)

_STDERR_HINT_MAX = 500

# Git subprocess retries (clone/fetch) deliberately retry on ~all failures,
# not just network symptoms: the stderr text is too unreliable to classify
# (the same message can trail both transient and permanent causes), and the
# cost of retrying a permanent failure a few times is acceptable.


def _git_subprocess_error(stderr: str | None, message: str) -> ToolError:
    """Log a git subprocess failure at ERROR level and return a ToolError with a stderr hint."""
    safe_stderr = sanitize_url(_sanitize_git_stderr(stderr or ""))
    hint = safe_stderr.strip()[-_STDERR_HINT_MAX:]
    logger.error("%s\nstderr (last %d chars): %s", message, len(hint), hint)
    return ToolError(f"{message}: {hint}" if hint else message)


async def _run_git_cmd(
    command: list[str],
    *,
    label: str,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float | None = 3600,
    retry_transient: bool = False,
    retry_cleanup_path: Path | None = None,
) -> str | None:
    """Run a git subprocess with structured logging, timing, and error handling.

    Args:
        command: The git command to execute as a list of arguments.
        label: Human-readable description for log messages (e.g. "git fetch <url> branch=main").
        cwd: Working directory for the subprocess.
        env: Environment variables to pass to the subprocess.
        timeout: Timeout in seconds, or None for no timeout.
        retry_transient: Retry failed commands with exponential backoff,
            accepting that a permanent failure costs a few extra attempts,
            mirroring the HTTP retry policy in aiohttp_get_with_retries.
            Used for clone/fetch, whose failures are mostly network-related
            and whose stderr cannot be reliably classified as transient.
        retry_cleanup_path: Remove this directory before each retry. Needed
            for `git clone`, whose failed attempts leave a populated
            destination that git refuses to clone into again.

    Raises:
        ToolError: If the command fails or times out.
    """
    attempts = GIT_SUBPROCESS_MAX_RETRIES if retry_transient else 1
    for attempt in range(attempts):
        logger.info("%s", label)
        t0 = time.monotonic()
        try:
            coro = run_subprocess(command, cwd=cwd, env=env)
            if timeout is not None:
                returncode, stdout, stderr = await asyncio.wait_for(coro, timeout=timeout)
            else:
                returncode, stdout, stderr = await coro
        except TimeoutError:
            elapsed = time.monotonic() - t0
            logger.error("%s timed out after %.1fs", label, elapsed)
            raise ToolError(f"{label} timed out after {int(timeout)}s") from None
        elapsed = time.monotonic() - t0
        if returncode:
            if retry_transient and attempt < attempts - 1:
                if retry_cleanup_path is not None:
                    # A failed `git clone` leaves a populated destination and
                    # git refuses to clone into a non-empty directory — remove
                    # the partial clone so the retry starts clean.
                    await asyncio.to_thread(_remove_existing_clone_path, retry_cleanup_path)
                delay = GIT_SUBPROCESS_RETRY_BACKOFF_BASE * (2**attempt) + random.uniform(0, 1)  # noqa: S311
                logger.warning(
                    "%s failed (exit_code=%d, elapsed=%.1fs), retrying in %.1fs (attempt %d/%d)",
                    label,
                    returncode,
                    elapsed,
                    delay,
                    attempt + 1,
                    attempts,
                )
                await asyncio.sleep(delay)
                continue
            raise _git_subprocess_error(
                stderr, f"{label} failed (exit_code={returncode}, elapsed={elapsed:.1f}s)"
            )
        logger.info("%s completed in %.1fs", label, elapsed)
        return stdout
    return None  # unreachable: the loop always returns or raises


# GitLab access levels: Guest (10), Reporter (20), Developer (30),
# Maintainer (40), Owner (50)
DEVELOPER_ACCESS_LEVEL = 30

_FORK_READY_IMPORT_STATUSES = frozenset({"finished", "none"})
_FORK_READY_POLL_INTERVAL_SEC = 2.0
_FORK_READY_TIMEOUT_SEC = 110  # leave margin under fork_repository tool timeout


def _fork_api_project(fork: GitlabProject):
    """Return a python-gitlab Project object suitable for import_status polling.

    ``forks.create()`` returns a ``ProjectFork`` without ``refresh()``; always
    fetch the full project by path for status polling.
    """
    return fork.service.gitlab_instance.projects.get(f"{fork.namespace}/{fork.repo}")


def _wait_for_fork_ready(
    fork: GitlabProject,
    *,
    allow_not_found: bool = False,
) -> None:
    """Block until GitLab finishes provisioning a fork's git repository.

    Fork creation is asynchronous: the API returns before the repository
    accepts git pushes. Poll ``import_status`` until the fork is ready.
    """
    fork_path = f"{fork.namespace}/{fork.repo}"
    deadline = time.monotonic() + _FORK_READY_TIMEOUT_SEC
    transient_status_codes = {408, 409, 425, 429, 500, 502, 503, 504}
    if allow_not_found:
        # A newly created fork can briefly return 404 while GitLab provisions it.
        transient_status_codes.add(404)

    def check_status(repo: Any) -> bool:
        status = repo.attributes.get("import_status")
        if status in _FORK_READY_IMPORT_STATUSES:
            logger.info("Fork %s is ready (import_status=%s)", fork_path, status)
            return True
        if status == "failed":
            import_error = repo.attributes.get("import_error") or "unknown error"
            raise ToolError(f"Fork {fork_path} failed to import: {import_error}")
        return False

    while True:
        if time.monotonic() >= deadline:
            raise ToolError(f"Fork {fork_path} did not become ready within {_FORK_READY_TIMEOUT_SEC}s")
        try:
            repo = _fork_api_project(fork)
            if check_status(repo):
                return
        except (gitlab.GitlabError, requests.RequestException) as exc:
            if isinstance(exc, gitlab.GitlabError):
                status_code = exc.response_code
            else:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
            is_transient = status_code is None or status_code in transient_status_codes
            if not is_transient:
                raise ToolError(f"Failed to query fork project {fork_path}") from exc
            logger.warning(
                "Transient GitLab error while checking fork %s (status=%s); retrying",
                fork_path,
                status_code,
            )
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ToolError(f"Fork {fork_path} did not become ready within {_FORK_READY_TIMEOUT_SEC}s")

        logger.info(
            "Fork %s not ready yet, waiting %.0fs",
            fork_path,
            min(_FORK_READY_POLL_INTERVAL_SEC, remaining),
        )
        time.sleep(min(_FORK_READY_POLL_INTERVAL_SEC, remaining))


_GITLAB_COMMIT_RE = re.compile(r"^/(.+?)/-/commit/([0-9a-f]+)\.(?:patch|diff)$", re.IGNORECASE)


def _get_mock_git_env() -> dict[str, str] | None:
    """Build a subprocess ``env`` that scopes ``GIT_CONFIG_GLOBAL`` to the
    per-issue gitconfig when the MCP request carries a ``jira_issue`` in
    its ``_meta``.

    Falls back to ``None`` (inherit process env) when no per-issue
    gitconfig exists or when the request has no metadata.
    """
    try:
        ctx = request_ctx.get()
        meta = ctx.meta
    except LookupError:
        return None

    if meta is None:
        return None

    issue_key = getattr(meta, "jira_issue", None)
    if not issue_key:
        extra = getattr(meta, "__pydantic_extra__", None) or {}
        issue_key = extra.get("jira_issue")
    if not issue_key:
        return None

    base = Path(os.environ.get("GIT_REPO_BASEPATH", "/git-repos"))
    per_issue = base / f".mock_gitconfig_{issue_key}"
    if not per_issue.is_file():
        return None

    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = str(per_issue)
    logger.debug("Using per-issue gitconfig for %s: %s", issue_key, per_issue)
    return env


def _get_api_diff_url(url: str) -> str:
    """Convert a GitLab commit .patch/.diff web URL to an API diff URL.

    Returns the API URL for private Red Hat GitLab repos, or the original URL
    unchanged for public repos and non-GitLab hosts.
    """
    if not is_private_gitlab(url):
        return url

    parsed = urlparse(url)
    match = _GITLAB_COMMIT_RE.match(parsed.path)
    if not match:
        return url

    project_path = match.group(1)
    sha = match.group(2)
    encoded_path = quote(project_path, safe="")
    host = f"{parsed.hostname}:{parsed.port}" if parsed.port else parsed.hostname
    return (
        f"https://{host}/api/v4/projects/{encoded_path}/repository/commits/{sha}/diff"
        f"?per_page={GITLAB_COMMIT_DIFF_PAGE_SIZE}"
    )


_SENSITIVE_STDERR_RE = re.compile(
    r"authorization|basic\s+[A-Za-z0-9+/=]|token|password|credential",
    re.IGNORECASE,
)


def _sanitize_git_stderr(text: str) -> str:
    """Filter out lines from git stderr that may contain auth credentials."""
    return "\n".join(line for line in text.splitlines() if not _SENSITIVE_STDERR_RE.search(line))


def _remove_existing_clone_path(clone_path: Path) -> None:
    """Remove ``clone_path`` if it exists, only under allowed base directories."""
    if not clone_path.exists():
        return
    allowed_parents = {
        Path(os.environ.get("GIT_REPO_BASEPATH", "/git-repos")),
        Path("/tmp"),  # noqa: S108
    }
    if not any(clone_path.resolve().is_relative_to(p) for p in allowed_parents):
        raise ToolError(f"Refusing to remove {clone_path}: not under an allowed base directory")
    try:
        shutil.rmtree(clone_path)
    except FileNotFoundError:
        # A missing root means another shared-volume client completed cleanup.
        # A missing child can leave stale files in the root, so preserve it.
        if clone_path.exists():
            raise


def _get_git_auth_args(repository_url: str) -> list[str]:
    """Return ``git -c`` args that authenticate via HTTP Basic auth.

    Uses the common ``is_private_gitlab`` guard so the token is never sent
    to unrelated hosts. Passing auth via
    ``http.extraheader`` keeps the URL clean, which lets ``insteadOf``
    rewrites (mock repos) work without special-casing.

    Args:
        repository_url: The git remote URL to authenticate against.

    Returns:
        A list of ``-c http.extraheader=…`` args for private Red Hat
        GitLab repos, or an empty list otherwise.
    """
    if is_private_gitlab(repository_url) and (token := os.getenv("GITLAB_TOKEN")):
        credentials = base64.b64encode(f"oauth2:{token}".encode()).decode()
        return ["-c", f"http.extraheader=Authorization: Basic {credentials}"]
    return []


def _parse_merge_request_url(merge_request_url: str) -> tuple[str, int]:
    """Extract the full GitLab project path and MR IID from a web URL."""
    parsed_url = urlparse(merge_request_url)
    match = re.fullmatch(
        r"/(?P<project_path>[^/]+(?:/[^/]+)+)/-/merge_requests/(?P<mr_id>\d+)(?:/.*)?",
        parsed_url.path,
    )
    if parsed_url.scheme != "https" or parsed_url.hostname != "gitlab.com" or not match:
        raise ToolError(f"Could not parse merge request URL: {merge_request_url}")
    return match.group("project_path"), int(match.group("mr_id"))


async def _get_merge_request_from_url(merge_request_url: str) -> GitlabPullRequest:
    """
    Helper function to parse a merge request URL and return the MR object.

    Returns:
        The GitLab merge request (PullRequest) object
    """
    # GitLab project paths may contain arbitrarily nested subgroups.
    project_path, mr_id = _parse_merge_request_url(merge_request_url)

    project_url = f"https://gitlab.com/{project_path}"
    logger.info(f"Connecting to GitLab API for merge request: {project_url}")
    project = await asyncio.to_thread(get_project, url=project_url, token=os.getenv("GITLAB_TOKEN"))

    return await asyncio.to_thread(project.get_pr, mr_id)


async def _fetch_authorized_comments_from_merge_request_url(
    merge_request_url: str,
) -> list[MergeRequestComment]:
    mr = await _get_merge_request_from_url(merge_request_url)

    def get_authorized_comments():
        discussions = mr._raw_pr.discussions.list(get_all=True)

        authorized_member_ids = _get_authorized_member_ids(mr.target_project)

        authorized_comments = []
        for discussion in discussions:
            try:
                if not (notes := discussion.attributes.get("notes")):
                    continue

                first_note = notes[0]

                if first_note.get("system"):
                    continue

                author = first_note.get("author", {})
                author_id = author.get("id")
                if not author_id or author_id not in authorized_member_ids:
                    continue

                file_path, line_number, line_type = _extract_position_info(first_note)

                replies = [
                    reply
                    for note in notes[1:]
                    if (reply := _process_reply(authorized_member_ids, note)) is not None
                ]

                authorized_comments.append(
                    MergeRequestComment(
                        author=author.get("username"),
                        message=first_note.get("body"),
                        created_at=first_note.get("created_at"),
                        file_path=file_path,
                        line_number=line_number,
                        line_type=line_type,
                        discussion_id=getattr(discussion, "id", ""),
                        note_id=first_note.get("id"),
                        replies=replies,
                    )
                )
            except Exception as e:
                logger.warning(f"Failed to process discussion: {e}")
                continue

        return authorized_comments

    return await asyncio.to_thread(get_authorized_comments)


class GetGitlabProjectIdToolInput(BaseModel):
    repository: str = Field(description="GitLab repository URL (e.g. https://gitlab.com/group/repo.git)")


class GetGitlabProjectIdTool(
    Tool[GetGitlabProjectIdToolInput, ToolRunOptions, JSONToolOutput[dict[str, Any]]]
):
    name = "get_gitlab_project_id"
    timeout = 30
    description = """
    Returns the numeric GitLab project ID and path for a repository URL.
    """
    input_schema = GetGitlabProjectIdToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetGitlabProjectIdToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict[str, Any]]:
        repository = tool_input.repository
        path = urlparse(repository).path.strip("/").removesuffix(".git")
        encoded = quote(path, safe="")
        url = f"https://gitlab.com/api/v4/projects/{encoded}"
        headers = gitlab_headers(f"https://gitlab.com/{path}")
        with tool_error_context(
            "Failed to resolve GitLab project",
            repository=repository,
        ):
            async with (
                aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session,
                aiohttp_get_with_retries(session, url, headers=headers) as response,
            ):
                response.raise_for_status()
                project = await response.json()

        return JSONToolOutput(result={"id": project["id"], "path": project["path_with_namespace"]})


class ForkRepositoryToolInput(BaseModel):
    repository: str = Field(description="Repository URL")


class ForkRepositoryTool(Tool[ForkRepositoryToolInput, ToolRunOptions, StringToolOutput]):
    name = "fork_repository"
    timeout = 120
    description = """
    Creates a new fork of the specified repository if it doesn't exist yet,
    otherwise gets the existing fork. Returns a clonable git URL of the fork.
    """
    input_schema = ForkRepositoryToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ForkRepositoryToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        repository = tool_input.repository
        logger.info(f"Connecting to GitLab API to fork repository: {repository}")
        with tool_error_context(
            "Failed to fork repository",
            repository=repository,
        ):
            project = await asyncio.to_thread(get_project, url=repository, token=os.getenv("GITLAB_TOKEN"))
            if not project:
                raise ToolError("Failed to get the specified repository")

            if urlparse(project.service.instance_url).hostname != "gitlab.com":
                raise ToolError("Unexpected git forge, expected gitlab.com/redhat")

            namespace = project.gitlab_repo.namespace["full_path"].split("/")
            if not namespace or namespace[0] != "redhat":
                raise ToolError("Unexpected GitLab project, expected gitlab.com/redhat")

            fork_namespace = os.getenv("FORK_NAMESPACE")

            def get_fork():
                target = fork_namespace or project.service.user.get_username()
                for fork in project.get_forks():
                    if fork.gitlab_repo.namespace["full_path"] == target:
                        return fork
                return None

            if fork := await asyncio.to_thread(get_fork):
                # An existing GitLab project may still be an incomplete or failed
                # fork. Validate repository provisioning before returning its URL.
                await asyncio.to_thread(_wait_for_fork_ready, fork)
                return StringToolOutput(result=fork.get_git_urls()["git"])

            def create_fork():
                prefix = "_".join(ns.replace("centos-stream", "centos") for ns in namespace[1:])
                fork_name = (f"{prefix}_" if prefix else "") + project.gitlab_repo.name
                data = {"name": fork_name, "path": fork_name}
                if fork_namespace:
                    data["namespace"] = fork_namespace
                try:
                    fork = project.gitlab_repo.forks.create(data=data)
                except GitlabAPIException:
                    if not fork_namespace:
                        raise
                    logger.info("Fork creation failed, checking if it was created by another deployment")
                    fork = get_fork()
                    if not fork:
                        raise
                    return fork
                return GitlabProject(
                    namespace=fork.namespace["full_path"],
                    service=project.service,
                    repo=fork.path,
                )

            fork = await asyncio.to_thread(create_fork)
            if not fork:
                raise ToolError("Failed to fork the specified repository")
            await asyncio.to_thread(_wait_for_fork_ready, fork, allow_not_found=True)
            return StringToolOutput(result=fork.get_git_urls()["git"])


class OpenMergeRequestToolInput(BaseModel):
    fork_url: str = Field(description="URL of the fork to open the MR from")
    title: str = Field(description="MR title")
    description: str = Field(description="MR description")
    target: str = Field(description="Target branch (in the original repository)")
    source: str = Field(description="Source branch (in the fork)")
    labels: list[str] | None = Field(
        default=None,
        description="Labels to set on the MR at creation time (atomic, avoids webhook race)",
    )


class OpenMergeRequestTool(
    Tool[
        OpenMergeRequestToolInput,
        ToolRunOptions,
        JSONToolOutput[OpenMergeRequestResult],
    ]
):
    name = "open_merge_request"
    timeout = 120
    description = """
    Opens a new merge request from the specified fork against its original repository.

    Returns the merge request URL and whether the MR was newly created (False if an existing MR was reused).
    """
    input_schema = OpenMergeRequestToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    @staticmethod
    def _create_mr(project, title, description, target, source, labels):
        parameters = {
            "source_branch": source,
            "target_branch": target,
            "title": title,
            "description": description,
        }
        if labels:
            parameters["labels"] = ",".join(labels)
        if project.is_fork:
            parameters["target_project_id"] = project.parent.gitlab_repo.attributes["id"]
        target_project = project.parent if project.is_fork else project
        try:
            raw_mr = project.gitlab_repo.mergerequests.create(parameters)
        except gitlab.GitlabError as ex:
            raise GitlabAPIException() from ex
        return GitlabPullRequest(raw_mr, target_project)

    async def _run(
        self,
        tool_input: OpenMergeRequestToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[OpenMergeRequestResult]:
        fork_url = tool_input.fork_url
        title = tool_input.title
        description = tool_input.description
        target = tool_input.target
        source = tool_input.source
        labels = tool_input.labels
        logger.info(f"Connecting to GitLab API to open merge request from fork: {fork_url}")
        with tool_error_context(
            "Failed to open merge request",
            fork_url=fork_url,
            source=source,
            target=target,
        ):
            project = await asyncio.to_thread(get_project, url=fork_url, token=os.getenv("GITLAB_TOKEN"))
            if not project:
                raise ToolError("Failed to get the specified fork")
            is_new_mr = True
            try:
                pr = await asyncio.to_thread(
                    self._create_mr, project, title, description, target, source, labels
                )
            except GitlabAPIException as ex:
                logger.info("Gitlab API exception: %s", ex)
                if ex.response_code == 409:
                    prs = await asyncio.to_thread(project.parent.get_pr_list)
                    for pr in prs:
                        if pr.source_branch == source and pr.target_branch == target:
                            logger.info("Reusing existing MR %s", pr)
                            pr.description = description
                            pr.title = title
                            is_new_mr = False
                            break
                    else:
                        raise
                else:
                    raise
            if not pr:
                raise ToolError("No merge request was created or found")

        return JSONToolOutput(result=OpenMergeRequestResult(url=pr.url, is_new_mr=is_new_mr))


class GetInternalRhelBranchesToolInput(BaseModel):
    package: str = Field(description="Package name to check branches for")


class GetInternalRhelBranchesTool(
    Tool[GetInternalRhelBranchesToolInput, ToolRunOptions, JSONToolOutput[list[str]]]
):
    name = "get_internal_rhel_branches"
    timeout = 120
    description = """
    Gets the list of branches in the internal RHEL dist-git repository for the specified package.
    Returns a list of branch names.
    """
    input_schema = GetInternalRhelBranchesToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetInternalRhelBranchesToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[str]]:
        package = tool_input.package
        repository_url = f"https://gitlab.com/redhat/rhel/rpms/{package}"
        logger.info(f"Connecting to GitLab API to get branches for package: {repository_url}")

        with tool_error_context(
            f"Failed to get branches for package {package}",
            package=package,
            repository_url=repository_url,
        ):
            try:
                project = await asyncio.to_thread(
                    get_project, url=repository_url, token=os.getenv("GITLAB_TOKEN")
                )
                if not project:
                    raise ToolError(f"Failed to get repository for package: {package}")

                branches = await asyncio.to_thread(project.get_branches)
            except OgrException as ex:
                raise ToolError(f"{type(ex).__name__}: {redact_credentials(str(ex))[:500]}") from ex

        logger.info(f"Found {len(branches)} branches for package {package}: {branches}")
        return JSONToolOutput(result=branches)


class CloneRepositoryToolInput(BaseModel):
    repository: str = Field(description="Repository to clone")
    branch: str | None = Field(default=None, description="Branch to clone. If omitted, all refs are fetched.")
    clone_path: AbsolutePath = Field(
        description="Absolute path under the shared /git-repos volume where to clone the repository"
    )


class CloneRepositoryTool(Tool[CloneRepositoryToolInput, ToolRunOptions, StringToolOutput]):
    name = "clone_repository"
    timeout = 3600
    description = """
    Clones the specified repository to the given local path.
    If branch is specified, only that branch is fetched and checked out.
    If branch is omitted, all refs are fetched (useful when you need access to
    specific commits across any branch).
    """
    input_schema = CloneRepositoryToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: CloneRepositoryToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        repository = tool_input.repository
        branch = tool_input.branch
        clone_path = tool_input.clone_path

        with tool_error_context(
            "Failed to clone repository",
            repository=repository,
            branch=str(branch),
            clone_path=str(clone_path),
        ):
            basepath = Path(os.getenv("GIT_REPO_BASEPATH", "/git-repos")).resolve()
            resolved = clone_path.resolve()
            if resolved == basepath or not resolved.is_relative_to(basepath):
                raise ToolError(f"clone_path must be under {basepath} (the shared volume). Got: {clone_path}")
            clone_path = resolved

            await clean_stale_repositories()

            auth_args = _get_git_auth_args(repository)
            git_env = _get_mock_git_env()

            safe_url = sanitize_url(repository)

            await asyncio.to_thread(_remove_existing_clone_path, clone_path)

            if branch:
                clone_path.mkdir(parents=True, exist_ok=True)
                await _run_git_cmd(
                    ["git", "init", "-b", "_ymir_init"],
                    label=f"git init {clone_path}",
                    cwd=clone_path,
                    env=git_env,
                    timeout=None,
                )

                await _run_git_cmd(
                    ["git", *auth_args, "fetch", repository, f"refs/heads/{branch}:refs/heads/{branch}"],
                    label=f"git fetch {safe_url} branch={branch}",
                    cwd=clone_path,
                    env=git_env,
                    retry_transient=True,
                )

                await _run_git_cmd(
                    ["git", "checkout", branch],
                    label=f"git checkout branch={branch}",
                    cwd=clone_path,
                    env=git_env,
                    timeout=None,
                )
            else:
                clone_path.parent.mkdir(parents=True, exist_ok=True)
                await _run_git_cmd(
                    ["git", *auth_args, "clone", repository, str(clone_path)],
                    label=f"git clone {safe_url}",
                    env=git_env,
                    retry_transient=True,
                    retry_cleanup_path=clone_path,
                )

        return StringToolOutput(result=f"Successfully cloned the specified repository to {clone_path}")


class PushToRemoteRepositoryToolInput(BaseModel):
    repository: str = Field(description="Repository URL")
    clone_path: AbsolutePath = Field(description="Absolute path to local clone of the repository")
    branch: str = Field(description="Branch to push")
    force: bool = Field(default=False, description="Whether to overwrite the remote ref")
    lease_sha: str | None = Field(
        default=None,
        description=(
            "Expected remote head SHA; push with --force-with-lease=<branch>:<sha> "
            "instead of an unconditional force push"
        ),
    )


class PushToRemoteRepositoryTool(Tool[PushToRemoteRepositoryToolInput, ToolRunOptions, StringToolOutput]):
    name = "push_to_remote_repository"
    timeout = 3600
    description = """
    Pushes the specified branch from a local clone to the specified remote repository.
    """
    input_schema = PushToRemoteRepositoryToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: PushToRemoteRepositoryToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        repository = tool_input.repository
        branch = tool_input.branch
        clone_path = tool_input.clone_path
        force = tool_input.force
        safe_url = sanitize_url(repository)

        with tool_error_context(
            "Failed to push to remote repository",
            repository=safe_url,
            branch=branch,
            clone_path=str(clone_path),
            force=str(force),
        ):
            auth_args = _get_git_auth_args(repository)
            git_env = _get_mock_git_env()

            command = ["git", *auth_args, "push"]
            if tool_input.lease_sha:
                command.append(f"--force-with-lease={branch}:{tool_input.lease_sha}")
            elif force:
                command.append("--force")
            command.extend([repository, branch])

            await _run_git_cmd(
                command,
                label=f"git push {safe_url} branch={branch} force={force}",
                cwd=clone_path,
                env=git_env,
                timeout=None,
            )

        return StringToolOutput(result=f"Successfully pushed the specified branch to {safe_url}")


class FetchBranchToolInput(BaseModel):
    repository: str = Field(description="Remote repository URL to fetch from")
    branch: str = Field(description="Branch name to fetch")
    clone_path: AbsolutePath = Field(description="Absolute path to the local clone")


class FetchBranchTool(Tool[FetchBranchToolInput, ToolRunOptions, StringToolOutput]):
    name = "fetch_branch"
    timeout = 3600
    description = """
    Fetches a single branch from a remote repository into a local clone.
    The branch is created as a local ref.
    """
    input_schema = FetchBranchToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: FetchBranchToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        repository = tool_input.repository
        branch = tool_input.branch
        clone_path = tool_input.clone_path
        safe_url = sanitize_url(repository)

        with tool_error_context(
            "Failed to fetch branch",
            repository=safe_url,
            branch=branch,
            clone_path=str(clone_path),
        ):
            auth_args = _get_git_auth_args(repository)
            git_env = _get_mock_git_env()

            await _run_git_cmd(
                ["git", *auth_args, "fetch", repository, f"refs/heads/{branch}:refs/heads/{branch}"],
                label=f"git fetch {safe_url} branch={branch}",
                cwd=clone_path,
                env=git_env,
                timeout=None,
                retry_transient=True,
            )

        return StringToolOutput(result=f"Successfully fetched branch {branch} from {safe_url}")


class FetchCommitToolInput(BaseModel):
    repository: str = Field(description="Remote repository URL to fetch from")
    commit_sha: str = Field(
        description="Full commit SHA to fetch",
        pattern=r"^[0-9a-fA-F]{40}$",
    )
    clone_path: AbsolutePath = Field(description="Absolute path to the local clone")


class FetchCommitTool(Tool[FetchCommitToolInput, ToolRunOptions, StringToolOutput]):
    name = "fetch_commit"
    timeout = 3600
    description = """
    Fetches a full commit SHA from a remote repository into a namespaced local ref.
    """
    input_schema = FetchCommitToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: FetchCommitToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        repository = tool_input.repository
        commit_sha = tool_input.commit_sha.lower()
        clone_path = tool_input.clone_path
        destination = f"refs/ymir/zstream/{commit_sha}"
        safe_url = sanitize_url(repository)
        auth_args = _get_git_auth_args(repository)
        git_env = _get_mock_git_env()

        await _run_git_cmd(
            [
                "git",
                *auth_args,
                "fetch",
                repository,
                f"{commit_sha}:{destination}",
                "--no-tags",
            ],
            label=f"git fetch {safe_url} commit={commit_sha}",
            cwd=clone_path,
            env=git_env,
            timeout=None,
            retry_transient=True,
        )

        return StringToolOutput(result=destination)


class GetRemoteBranchHeadToolInput(BaseModel):
    repository: str = Field(description="Remote repository URL to inspect")
    branch: str = Field(
        description="Branch whose exact head commit should be returned",
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$",
    )


class GetRemoteBranchHeadTool(Tool[GetRemoteBranchHeadToolInput, ToolRunOptions, StringToolOutput]):
    name = "get_remote_branch_head"
    timeout = 3600
    description = "Returns the exact commit currently referenced by a remote branch."
    input_schema = GetRemoteBranchHeadToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetRemoteBranchHeadToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        repository = tool_input.repository
        branch = tool_input.branch
        remote_ref = f"refs/heads/{branch}"
        safe_url = sanitize_url(repository)
        stdout = await _run_git_cmd(
            [
                "git",
                *_get_git_auth_args(repository),
                "ls-remote",
                "--heads",
                repository,
                remote_ref,
            ],
            label=f"git ls-remote {safe_url} branch={branch}",
            env=_get_mock_git_env(),
            timeout=None,
        )

        matching_heads = []
        for line in (stdout or "").splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[1] == remote_ref:
                matching_heads.append(fields[0])
        if len(matching_heads) != 1 or not re.fullmatch(r"[0-9a-fA-F]{40}", matching_heads[0]):
            raise ToolError(f"Could not resolve exact head of {remote_ref} on {safe_url}")
        return StringToolOutput(result=matching_heads[0].lower())


class AddMergeRequestLabelsToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    labels: list[str] = Field(description="List of labels to add to the merge request")


class AddMergeRequestLabelsTool(Tool[AddMergeRequestLabelsToolInput, ToolRunOptions, StringToolOutput]):
    name = "add_merge_request_labels"
    timeout = 120
    description = """
    Adds labels to an existing merge request.
    """
    input_schema = AddMergeRequestLabelsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: AddMergeRequestLabelsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        merge_request_url = tool_input.merge_request_url
        labels = tool_input.labels
        with tool_error_context(
            "Failed to add labels to merge request",
            merge_request_url=merge_request_url,
            labels=str(labels),
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def _add_labels():
                # Server-side add_labels in one update: never send a reconstructed full label list,
                # which could overwrite concurrent label changes.
                mr._raw_pr.manager.update(mr._raw_pr.get_id(), {"add_labels": ",".join(labels)})

            await asyncio.to_thread(_add_labels)
        return StringToolOutput(
            result=f"Successfully added labels {labels} to merge request {merge_request_url}"
        )


class RemoveMergeRequestLabelsToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    labels: list[str] = Field(description="List of labels to remove from the merge request")
    add_labels: list[str] = Field(
        default_factory=list,
        description="Optional labels to add in the same atomic update (e.g. a lifecycle transition)",
    )


class RemoveMergeRequestLabelsTool(Tool[RemoveMergeRequestLabelsToolInput, ToolRunOptions, StringToolOutput]):
    name = "remove_merge_request_labels"
    timeout = 120
    description = """
    Removes labels from an existing merge request, optionally adding other labels
    in the same atomic update (add_labels).
    """
    input_schema = RemoveMergeRequestLabelsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: RemoveMergeRequestLabelsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        merge_request_url = tool_input.merge_request_url
        labels = tool_input.labels
        with tool_error_context(
            "Failed to remove labels from merge request",
            merge_request_url=merge_request_url,
            labels=str(labels),
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def _remove_labels():
                # Server-side mutation: never send a reconstructed full label list, which
                # could overwrite concurrent label changes.
                data = {"remove_labels": ",".join(labels)}
                if tool_input.add_labels:
                    data["add_labels"] = ",".join(tool_input.add_labels)
                mr._raw_pr.manager.update(mr._raw_pr.get_id(), data)

            await asyncio.to_thread(_remove_labels)
        return StringToolOutput(
            result=f"Successfully removed labels {labels} from merge request {merge_request_url}"
        )


class SetMergeRequestReviewersToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    reviewer_ids: list[int] = Field(description="List of GitLab user IDs to set as reviewers")


class SetMergeRequestReviewersTool(Tool[SetMergeRequestReviewersToolInput, ToolRunOptions, StringToolOutput]):
    name = "set_merge_request_reviewers"
    timeout = 120
    description = """
    Sets reviewers on an existing merge request.
    """
    input_schema = SetMergeRequestReviewersToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: SetMergeRequestReviewersToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        merge_request_url = tool_input.merge_request_url
        reviewer_ids = tool_input.reviewer_ids
        with tool_error_context(
            "Failed to set reviewers on merge request",
            merge_request_url=merge_request_url,
            reviewer_ids=str(reviewer_ids),
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def set_reviewers():
                mr._raw_pr.reviewer_ids = reviewer_ids
                mr._raw_pr.save()

            await asyncio.to_thread(set_reviewers)
        return StringToolOutput(
            result=f"Successfully set reviewers {reviewer_ids} on merge request {merge_request_url}"
        )


class ResolveReviewersToolInput(BaseModel):
    package: str = Field(description="RPM package name")
    dist_git_branch: str = Field(description="Target dist-git branch")


class ResolveReviewersTool(Tool[ResolveReviewersToolInput, ToolRunOptions, JSONToolOutput[list[int]]]):
    name = "resolve_reviewers"
    timeout = 120
    description = """
    Resolve reviewer GitLab user IDs for a package from bugzilla component contacts.
    """
    input_schema = ResolveReviewersToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ResolveReviewersToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[int]]:
        from ymir.tools.privileged.reviewer_resolver import resolve_reviewers

        with tool_error_context(
            "Failed to resolve reviewers",
            package=tool_input.package,
            dist_git_branch=tool_input.dist_git_branch,
        ):
            reviewer_ids = await resolve_reviewers(tool_input.package, tool_input.dist_git_branch)
        return JSONToolOutput(result=reviewer_ids)


class ResolveQeReviewersTool(Tool[ResolveReviewersToolInput, ToolRunOptions, JSONToolOutput[list[int]]]):
    name = "resolve_qe_reviewers"
    timeout = 120
    description = """
    Resolve QE reviewer GitLab user IDs for a package from the bugzilla QA Contact.
    """
    input_schema = ResolveReviewersToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ResolveReviewersToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[int]]:
        from ymir.tools.privileged.reviewer_resolver import resolve_qe_reviewers

        reviewer_ids = await resolve_qe_reviewers(tool_input.package, tool_input.dist_git_branch)
        return JSONToolOutput(result=reviewer_ids)


class AddMergeRequestCommentToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    comment: str = Field(description="Comment text")


class AddMergeRequestCommentTool(Tool[AddMergeRequestCommentToolInput, ToolRunOptions, StringToolOutput]):
    name = "add_merge_request_comment"
    timeout = 120
    description = """
    Adds a comment to an existing merge request.
    """
    input_schema = AddMergeRequestCommentToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: AddMergeRequestCommentToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        merge_request_url = tool_input.merge_request_url
        comment = tool_input.comment
        with tool_error_context(
            "Failed to add comment to merge request",
            merge_request_url=merge_request_url,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)
            await asyncio.to_thread(mr._raw_pr.notes.create, {"body": comment})
        return StringToolOutput(result=f"Successfully added comment to merge request {merge_request_url}")


class UpdateMergeRequestCommentToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    note_id: int = Field(description="ID of the existing comment/note to update")
    comment: str = Field(description="New comment text to replace the existing comment's body")


class UpdateMergeRequestCommentTool(
    Tool[UpdateMergeRequestCommentToolInput, ToolRunOptions, StringToolOutput]
):
    name = "update_merge_request_comment"
    timeout = 120
    description = """
    Updates the body of an existing comment/note on a merge request in place,
    identified by its note_id, instead of posting a new comment.
    """
    input_schema = UpdateMergeRequestCommentToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: UpdateMergeRequestCommentToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        merge_request_url = tool_input.merge_request_url
        note_id = tool_input.note_id
        comment = tool_input.comment
        with tool_error_context(
            "Failed to update comment on merge request",
            merge_request_url=merge_request_url,
            note_id=note_id,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def update_note():
                try:
                    note = mr._raw_pr.notes.get(note_id)
                except gitlab.GitlabGetError as ex:
                    raise ToolError(f"Note {note_id} not found on merge request {merge_request_url}") from ex
                note.body = comment
                note.save()

            await asyncio.to_thread(update_note)
        return StringToolOutput(
            result=f"Successfully updated comment {note_id} on merge request {merge_request_url}"
        )


class AddBlockingMergeRequestCommentToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    comment: str = Field(description="Comment text to add as a blocking discussion")


class AddBlockingMergeRequestCommentTool(
    Tool[AddBlockingMergeRequestCommentToolInput, ToolRunOptions, StringToolOutput]
):
    name = "add_blocking_merge_request_comment"
    timeout = 120
    description = """
    Adds a blocking (unresolved) comment/discussion to an existing merge request.
    This will block the MR from being merged until the discussion is resolved.
    Checks if the exact same comment already exists (resolved or unresolved) before adding.
    """
    input_schema = AddBlockingMergeRequestCommentToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: AddBlockingMergeRequestCommentToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        merge_request_url = tool_input.merge_request_url
        comment = tool_input.comment
        with tool_error_context(
            "Failed to add blocking comment to merge request",
            merge_request_url=merge_request_url,
            blocking_comment=tool_input.comment,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def check_existing_comment():
                discussions = mr._raw_pr.discussions.list(get_all=True)

                blocking_comment_message = comment.strip()

                for discussion in discussions:
                    notes = discussion.attributes.get("notes", [])
                    if notes and notes[0].get("body", "").strip() == blocking_comment_message:
                        return True

                return False

            exists = await asyncio.to_thread(check_existing_comment)
            if exists:
                return StringToolOutput(
                    result=f"Comment already exists in merge request "
                    f"{merge_request_url}, not adding duplicate"
                )

            await asyncio.to_thread(
                mr._raw_pr.discussions.create,
                {"body": comment},
            )

        return StringToolOutput(
            result=f"Successfully added blocking comment to merge request {merge_request_url}"
        )


class RetryPipelineJobToolInput(BaseModel):
    project_url: str = Field(description="GitLab project URL")
    job_id: int = Field(description="Job ID to retry")


class RetryPipelineJobTool(Tool[RetryPipelineJobToolInput, ToolRunOptions, StringToolOutput]):
    name = "retry_pipeline_job"
    timeout = 120
    description = """
    Retries a specific job in a GitLab pipeline.
    """
    input_schema = RetryPipelineJobToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: RetryPipelineJobToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        project_url = tool_input.project_url
        job_id = tool_input.job_id
        logger.info(f"Connecting to GitLab API to retry job {job_id} for project: {project_url}")
        with tool_error_context(
            f"Failed to retry job {job_id}",
            project_url=project_url,
            job_id=job_id,
        ):
            project = await asyncio.to_thread(get_project, url=project_url, token=os.getenv("GITLAB_TOKEN"))

            def retry_gitlab_job():
                job = project.gitlab_repo.jobs.get(job_id)
                job.retry()
                return job

            job = await asyncio.to_thread(retry_gitlab_job)

        logger.info(f"Successfully retried job {job_id} for project {project_url}")
        return StringToolOutput(result=f"Successfully retried job {job_id}. Status: {job.status}")


class GetFailedPipelineJobsFromMergeRequestToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")


class GetFailedPipelineJobsFromMergeRequestTool(
    Tool[
        GetFailedPipelineJobsFromMergeRequestToolInput,
        ToolRunOptions,
        JSONToolOutput[list[FailedPipelineJob]],
    ]
):
    name = "get_failed_pipeline_jobs_from_merge_request"
    timeout = 120
    description = """
    Gets the failed pipeline jobs from the latest pipeline of a merge request.
    Returns a list of failed pipeline jobs with their details.
    """
    input_schema = GetFailedPipelineJobsFromMergeRequestToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetFailedPipelineJobsFromMergeRequestToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[FailedPipelineJob]]:
        merge_request_url = tool_input.merge_request_url
        with tool_error_context(
            "Failed to get failed jobs from merge request",
            merge_request_url=merge_request_url,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def get_latest_pipeline_jobs():
                if not hasattr(mr._raw_pr, "head_pipeline") or not mr._raw_pr.head_pipeline:
                    return []

                pipeline_id = mr._raw_pr.head_pipeline["id"]
                pipeline = mr.target_project.gitlab_repo.pipelines.get(pipeline_id)
                jobs = pipeline.jobs.list(get_all=True)

                namespace = mr.target_project.namespace
                repo = mr.target_project.repo
                return [
                    FailedPipelineJob(
                        id=str(job.id),
                        name=job.name,
                        url=f"https://gitlab.com/{namespace}/{repo}/-/jobs/{job.id}",
                        status=job.status,
                        stage=job.stage,
                        artifacts_url=(
                            f"https://gitlab.com/{namespace}/{repo}/-/jobs/{job.id}/artifacts/browse"
                            if hasattr(job, "artifacts_file") and job.artifacts_file
                            else ""
                        ),
                        allow_failure=getattr(job, "allow_failure", False),
                    )
                    for job in jobs
                    if job.status == "failed"
                ]

            failed_jobs = await asyncio.to_thread(get_latest_pipeline_jobs)

        logger.info(f"Found {len(failed_jobs)} failed jobs in latest pipeline for MR {merge_request_url}")
        return JSONToolOutput(result=failed_jobs)


class GetMergeRequestCommitMessagesToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")


class GetMergeRequestCommitMessagesTool(
    Tool[GetMergeRequestCommitMessagesToolInput, ToolRunOptions, JSONToolOutput[list[str]]]
):
    """Lists the full commit messages of a merge request's commits. Ymir's MRs
    carry their ``Resolves: RHEL-XXXXX`` footers only in commit messages, not
    in the MR description."""

    name = "get_merge_request_commit_messages"
    timeout = 120
    description = """
    Gets the full commit message of every commit in a merge request, in the
    order GitLab returns them. Use this to find footers such as
    "Resolves: RHEL-12345" that are only present in commit messages.
    """
    input_schema = GetMergeRequestCommitMessagesToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetMergeRequestCommitMessagesToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[str]]:
        merge_request_url = tool_input.merge_request_url
        with tool_error_context(
            "Failed to get commits from merge request",
            merge_request_url=merge_request_url,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def get_messages() -> list[str]:
                return [commit.message or "" for commit in mr._raw_pr.commits(get_all=True)]

            messages = await asyncio.to_thread(get_messages)

        return JSONToolOutput(result=messages)


class GetMergeRequestDiscussionsToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")


class GetMergeRequestDiscussionsTool(
    Tool[GetMergeRequestDiscussionsToolInput, ToolRunOptions, JSONToolOutput[list[MergeRequestDiscussion]]]
):
    """Lists a merge request's discussion threads, including each one's
    resolvable/resolved state. Unlike get_authorized_comments_from_merge_request
    or fetch_gitlab_mr_notes (which flatten discussions into plain notes and
    drop that state), this is how to find whether a bot-opened results
    thread -- e.g. OSCI bot's own pipeline results comment, which is itself a
    resolvable discussion -- is still open."""

    name = "get_merge_request_discussions"
    timeout = 120
    description = """
    Gets all discussion threads on a merge request, including each thread's
    resolvable/resolved state (lost by get_authorized_comments_from_merge_request
    and fetch_gitlab_mr_notes). Use this to find an OSCI bot results thread and
    check whether it's still unresolved before deciding whether to resolve it.
    """
    input_schema = GetMergeRequestDiscussionsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetMergeRequestDiscussionsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[MergeRequestDiscussion]]:
        merge_request_url = tool_input.merge_request_url
        with tool_error_context(
            "Failed to get discussions from merge request",
            merge_request_url=merge_request_url,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def get_discussions() -> list[MergeRequestDiscussion]:
                discussions = mr._raw_pr.discussions.list(get_all=True)
                result = []
                for discussion in discussions:
                    notes = discussion.attributes.get("notes") or []
                    first_note = notes[0] if notes else {}
                    result.append(
                        MergeRequestDiscussion(
                            discussion_id=str(getattr(discussion, "id", "")),
                            resolvable=first_note.get("resolvable"),
                            resolved=first_note.get("resolved"),
                            author=(first_note.get("author") or {}).get("username"),
                            created_at=first_note.get("created_at"),
                            body=first_note.get("body"),
                        )
                    )
                return result

            discussions = await asyncio.to_thread(get_discussions)

        return JSONToolOutput(result=discussions)


class ResolveMergeRequestDiscussionToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    discussion_id: str = Field(description="Discussion ID, from get_merge_request_discussions")


class ResolveMergeRequestDiscussionTool(
    Tool[ResolveMergeRequestDiscussionToolInput, ToolRunOptions, StringToolOutput]
):
    """Resolves a discussion thread on a merge request (the 'Resolve thread'
    button) -- e.g. an OSCI bot results thread left unresolved by a failing
    gating pipeline run, once judged safe to resolve. Only meaningful on a
    resolvable discussion."""

    name = "resolve_merge_request_discussion"
    timeout = 60
    description = """
    Resolves a discussion thread on a merge request (the 'Resolve thread'
    button). Use get_merge_request_discussions first to find the discussion_id
    and confirm it's resolvable and currently unresolved.
    """
    input_schema = ResolveMergeRequestDiscussionToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ResolveMergeRequestDiscussionToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        merge_request_url = tool_input.merge_request_url
        with tool_error_context(
            "Failed to resolve merge request discussion",
            merge_request_url=merge_request_url,
            discussion_id=tool_input.discussion_id,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def resolve_discussion() -> None:
                discussion = mr._raw_pr.discussions.get(tool_input.discussion_id)
                discussion.resolved = True
                discussion.save()

            await asyncio.to_thread(resolve_discussion)

        logger.info(f"Resolved discussion {tool_input.discussion_id} on MR {merge_request_url}")
        return StringToolOutput(result=f"Resolved discussion {tool_input.discussion_id}")


# Pipelines followed below the root of a pipeline tree. Bounded so one odd tree cannot run away.
_MAX_PIPELINE_TREE_SIZE = 20


class GetPipelineJobTraceToolInput(BaseModel):
    merge_request_url: str = Field(description="Any MR URL for the job's project (only the project is used)")
    job_id: str = Field(description="Pipeline job ID")
    root_pipeline_id: str | None = Field(
        default=None,
        description="Root pipeline of the job, e.g. the OSCI bot's pipeline. When given, the job may be in "
        "that pipeline or in a child pipeline of the same project reached through a bridge job.",
    )


def _mr_pipeline_refs(mr: GitlabPullRequest) -> list[Any]:
    return list(mr._raw_pr.pipelines.list(get_all=True))


def _pipeline_tree_job_ids(repo: Any, root_pipeline_id: str) -> set[str]:
    """Job IDs of a pipeline and of the child pipelines it triggers in the same project (through bridge jobs).
    Pipelines of other projects are not followed. Bounded by _MAX_PIPELINE_TREE_SIZE pipelines."""
    job_ids: set[str] = set()
    pending = [str(root_pipeline_id)]
    seen: set[str] = set()
    while pending and len(seen) < _MAX_PIPELINE_TREE_SIZE:
        pipeline_id = pending.pop()
        if pipeline_id in seen:
            continue
        seen.add(pipeline_id)
        pipeline = repo.pipelines.get(pipeline_id)
        job_ids.update(str(job.id) for job in pipeline.jobs.list(get_all=True))
        for bridge in pipeline.bridges.list(get_all=True):
            downstream = getattr(bridge, "downstream_pipeline", None) or {}
            if int(downstream.get("project_id") or -1) == int(repo.id) and downstream.get("id"):
                pending.append(str(downstream["id"]))
    return job_ids


class GetPipelineJobTraceTool(Tool[GetPipelineJobTraceToolInput, ToolRunOptions, JSONToolOutput[dict]]):
    """Finds the Testing Farm request a gating test job (osci.tier0,
    osci.installability, etc.) ran. That URL is only printed in the job's own
    log, so the trace is fetched and parsed here; the raw trace is never
    returned. The job must belong to one of the merge request's pipelines."""

    name = "get_pipeline_job_trace"
    timeout = 120
    description = """
    Returns the Testing Farm request of a gating test job of the merge request, as JSON
    {"request_id": ..., "artifacts_url": ...} (both null if the job's CI log has no Testing
    Farm URL). The job_id must belong to a pipeline of the given merge request, otherwise an
    error is raised. The raw trace is not returned.
    """
    input_schema = GetPipelineJobTraceToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetPipelineJobTraceToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[dict]:
        merge_request_url = tool_input.merge_request_url
        with tool_error_context(
            "Failed to fetch pipeline job trace",
            merge_request_url=merge_request_url,
            job_id=tool_input.job_id,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)

            def get_trace() -> str | None:
                repo = mr.target_project.gitlab_repo
                refs = _mr_pipeline_refs(mr)
                if tool_input.root_pipeline_id is not None:
                    if str(tool_input.root_pipeline_id) not in {str(ref.id) for ref in refs}:
                        return None
                    mr_job_ids = _pipeline_tree_job_ids(repo, tool_input.root_pipeline_id)
                else:
                    mr_job_ids = set()
                    for pipeline_ref in refs:
                        pipeline = repo.pipelines.get(pipeline_ref.id)
                        mr_job_ids.update(str(job.id) for job in pipeline.jobs.list(get_all=True))
                if str(tool_input.job_id) not in mr_job_ids:
                    return None
                job = repo.jobs.get(tool_input.job_id)
                return job.trace().decode("utf-8", errors="replace")

            trace = await asyncio.to_thread(get_trace)

        if trace is None:
            # Raised outside tool_error_context so the message reaches the caller.
            raise ToolError(f"Job {tool_input.job_id} is not part of any pipeline of {merge_request_url}")
        return JSONToolOutput(result=extract_tf_request_from_job_trace(trace))


def _get_authorized_member_ids(project: GitlabProject) -> set[int]:
    """
    Fetch all project members and return a set of IDs for members
    with Developer role or higher. This avoids N+1 API calls.
    """
    try:
        members = project.gitlab_repo.members_all.list(get_all=True)
        return {member.id for member in members if member.access_level >= DEVELOPER_ACCESS_LEVEL}
    except Exception as e:
        logger.warning(f"Failed to fetch project members: {e}")
        return set()


def _extract_position_info(note: dict) -> tuple[str, int | None, str]:
    """Extract file path, line number, and line type from a note's position."""
    if not (position := note.get("position")):
        return "", None, ""

    file_path = position.get("new_path", "") or position.get("old_path", "")
    new_line = position.get("new_line")
    old_line = position.get("old_line")

    if new_line and old_line:
        return file_path, new_line, "unchanged"
    if new_line:
        return file_path, new_line, "new"
    if old_line:
        return file_path, old_line, "old"

    return file_path, None, ""


def _process_reply(authorized_member_ids: set[int], note: dict) -> CommentReply | None:
    """Process a reply note and return CommentReply if author is authorized."""
    if note.get("system", False):
        return None

    try:
        author = note.get("author", {})
        author_id = author.get("id")
        if not author_id or author_id not in authorized_member_ids:
            return None

        return CommentReply(
            author=author.get("username"),
            message=note.get("body"),
            created_at=note.get("created_at"),
        )
    except Exception as e:
        logger.warning(f"Failed to process reply note: {e}")
        return None


class GetAuthorizedCommentsFromMergeRequestToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")


class GetAuthorizedCommentsFromMergeRequestTool(
    Tool[
        GetAuthorizedCommentsFromMergeRequestToolInput,
        ToolRunOptions,
        JSONToolOutput[list[MergeRequestComment]],
    ]
):
    name = "get_authorized_comments_from_merge_request"
    timeout = 120
    description = """
    Gets all comments from a merge request, filtered to only include
    comments from authorized members with Developer role or higher.
    """
    input_schema = GetAuthorizedCommentsFromMergeRequestToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetAuthorizedCommentsFromMergeRequestToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[MergeRequestComment]]:
        merge_request_url = tool_input.merge_request_url
        with tool_error_context(
            "Failed to get authorized comments from merge request",
            merge_request_url=merge_request_url,
        ):
            comments = await _fetch_authorized_comments_from_merge_request_url(merge_request_url)
        return JSONToolOutput(result=comments)


def _get_source_project(mr: GitlabPullRequest, allow_inaccessible: bool) -> GitlabProject | None:
    """Return the MR's source (fork) project. With allow_inaccessible, a 404 from GitLab (the fork is
    private and the token's user isn't a member) returns None instead of failing the whole lookup."""
    try:
        return mr.source_project
    except GitlabAPIException as e:
        if not allow_inaccessible:
            raise
        logger.warning("Source project of MR %s is not accessible, returning null source_repo: %s", mr.id, e)
        return None


class GetMergeRequestDetailsToolInput(BaseModel):
    merge_request_url: str = Field(description="URL of the merge request")
    allow_inaccessible_source: bool = Field(
        default=False,
        description=(
            "Return the MR even when its source (fork) project is not visible to the token. "
            "source_repo is null in that case. Only the source fork is skipped; the target is still required."
        ),
    )


class GetMergeRequestDetailsTool(
    Tool[
        GetMergeRequestDetailsToolInput,
        ToolRunOptions,
        JSONToolOutput[MergeRequestDetails],
    ]
):
    name = "get_merge_request_details"
    timeout = 120
    description = """
    Retrieves details about the specified merge request.
    """
    input_schema = GetMergeRequestDetailsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: GetMergeRequestDetailsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[MergeRequestDetails]:
        merge_request_url = tool_input.merge_request_url
        with tool_error_context(
            "Failed to get merge request details",
            merge_request_url=merge_request_url,
        ):
            mr = await _get_merge_request_from_url(merge_request_url)
            comments = await _fetch_authorized_comments_from_merge_request_url(merge_request_url)
            source_project = _get_source_project(mr, tool_input.allow_inaccessible_source)
            # The fork and target share one GitLab service and token, so the target identifies the user too
            username = (source_project or mr.target_project).service.user.get_username()
            return JSONToolOutput(
                result=MergeRequestDetails(
                    source_repo=source_project.get_git_urls()["git"] if source_project else None,
                    source_branch=mr.source_branch,
                    target_repo_name=mr.target_project.gitlab_repo.name,
                    target_branch=mr.target_branch,
                    title=mr.title,
                    description=mr.description,
                    last_updated_at=mr._raw_pr.updated_at,
                    comments=[c for c in comments if f"@{username}" in c.message],
                )
            )


MAX_PATCH_CONTENT_LENGTH = 2000
MAX_FULL_PATCH_CONTENT_LENGTH = 5_000_000
GITLAB_COMMIT_DIFF_PAGE_SIZE = 100
_PATCH_CONTENT_RE = re.compile(r"^(?:diff --git |@@ -\d)", re.MULTILINE)
_GITLAB_API_DIFF_RE = re.compile(r"^/api/v4/projects/[^/]+/repository/commits/[0-9a-f]+/diff$", re.IGNORECASE)


_GIT_PATH_ESCAPES = {'"': '\\"', "\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r"}


def _git_quote_path(path: str) -> str:
    """Quote a patch header path the way git does when it contains special characters."""

    def escape(char: str) -> str:
        if char in _GIT_PATH_ESCAPES:
            return _GIT_PATH_ESCAPES[char]
        if ord(char) < 0x20 or ord(char) == 0x7F:
            return f"\\{ord(char):03o}"
        return char

    escaped = "".join(escape(char) for char in path)
    return path if escaped == path else f'"{escaped}"'


def _api_mode_change(hunk: dict) -> tuple[str, str] | None:
    """Return (old, new) modes when a GitLab diff entry explicitly changes the file mode."""
    a_mode, b_mode = hunk.get("a_mode"), hunk.get("b_mode")
    modes = (a_mode, b_mode)
    if all(isinstance(mode, str) and mode != "0" for mode in modes) and a_mode != b_mode:
        return a_mode, b_mode
    return None


class GetPatchFromUrlToolInput(BaseModel):
    patch_url: str = Field(description="URL to a patch or diff file")


class GetPatchFromUrlTool(Tool[GetPatchFromUrlToolInput, ToolRunOptions, StringToolOutput]):
    name = "get_patch_from_url"
    timeout = 120
    description = """
    Fetches a patch/diff from a URL.
    Returns the patch content as text (truncated to the first 2000 characters for large patches).
    """
    input_schema = GetPatchFromUrlToolInput
    max_content_length: int | None = MAX_PATCH_CONTENT_LENGTH

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    @staticmethod
    def _truncate(text: str, max_length: int = MAX_PATCH_CONTENT_LENGTH) -> str:
        if len(text) <= max_length:
            return text
        return (
            text[:max_length]
            + f"\n\n[Content truncated - showing first {max_length} characters of {len(text)} total]"
        )

    @staticmethod
    def _parse_api_diff(request_url: str, text: str) -> list[dict] | None:
        """Return GitLab commit diff entries, or None if the response is not one."""
        if not _GITLAB_API_DIFF_RE.match(urlparse(request_url).path):
            return None
        try:
            hunks = json.loads(text)
        except json.decoder.JSONDecodeError:
            return None
        if not isinstance(hunks, list) or not all(
            isinstance(hunk, dict)
            and isinstance(hunk.get("old_path"), str)
            and isinstance(hunk.get("new_path"), str)
            and hunk["old_path"]
            and hunk["new_path"]
            and "diff" in hunk
            and (hunk["diff"] is None or isinstance(hunk["diff"], str))
            for hunk in hunks
        ):
            return None
        return hunks

    @staticmethod
    def _json_hunks_to_text(hunks: list[dict]) -> str:
        parts = []
        for hunk in hunks:
            old_path = hunk["old_path"]
            new_path = hunk["new_path"]
            a_path = _git_quote_path(f"a/{old_path}")
            b_path = _git_quote_path(f"b/{new_path}")
            a_mode = hunk.get("a_mode") or "0"
            b_mode = hunk.get("b_mode") or "0"
            diff = hunk.get("diff") or ""
            parts.append(f"diff --git {a_path} {b_path}")
            if hunk.get("new_file"):
                parts.append(f"new file mode {b_mode if b_mode != '0' else '100644'}")
            elif hunk.get("deleted_file"):
                parts.append(f"deleted file mode {a_mode if a_mode != '0' else '100644'}")
            elif mode_change := _api_mode_change(hunk):
                parts.append(f"old mode {mode_change[0]}")
                parts.append(f"new mode {mode_change[1]}")
            if hunk.get("renamed_file"):
                parts.append(f"rename from {_git_quote_path(old_path)}")
                parts.append(f"rename to {_git_quote_path(new_path)}")
            # git rejects ---/+++ lines that are not followed by a hunk.
            if diff:
                parts.append("--- /dev/null" if hunk.get("new_file") else f"--- {a_path}")
                parts.append("+++ /dev/null" if hunk.get("deleted_file") else f"+++ {b_path}")
                parts.append(diff.removesuffix("\n"))
        return "".join(f"{part}\n" for part in parts)

    async def _run(
        self,
        tool_input: GetPatchFromUrlToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        patch_url = tool_input.patch_url
        request_url = _get_api_diff_url(patch_url)
        headers = gitlab_headers(patch_url)
        authenticated = "PRIVATE-TOKEN" in headers
        if authenticated:
            request_url = urlparse(request_url)._replace(scheme="https").geturl()
        complete = self.max_content_length is None
        oversized = False
        next_page = prev_page = ""
        text = ""

        with tool_error_context(
            f"Failed to fetch patch from {patch_url}",
            patch_url=patch_url,
            request_url=request_url,
        ):
            async with (
                aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session,
                aiohttp_get_with_retries(
                    session,
                    request_url,
                    yield_final_retryable_response=True,
                    headers=headers,
                    # Never forward the GitLab token to a redirect target.
                    allow_redirects=not authenticated,
                ) as response,
            ):
                status = response.status
                if status < 300:
                    next_page = (response.headers.get("X-Next-Page") or "").strip()
                    prev_page = (response.headers.get("X-Prev-Page") or "").strip()
                    if complete:
                        text, oversized = await self._read_limited(response)
                    else:
                        text = await response.text()

        if complete and status != 200:
            # Anything else, e.g. 206 Partial Content, may carry an incomplete body.
            raise ToolError(f"Error: Failed to fetch patch from {patch_url}: HTTP {status}")
        if status >= 300:
            message = f"Error: Failed to fetch patch from {patch_url}: HTTP {status}"
            # We return Error string instead of ToolError, because status >= 400
            # on for example badly formatted URL is not a tool error and
            # should not be flagged
            return StringToolOutput(result=message)
        if oversized:
            raise ToolError(f"Patch from {patch_url} exceeds the {MAX_FULL_PATCH_CONTENT_LENGTH} byte limit")

        hunks = self._parse_api_diff(request_url, text)
        if hunks is not None:
            if complete:
                self._ensure_complete_api_diff(patch_url, hunks, next_page or prev_page)
                await self._ensure_diff_matches_commit_stats(patch_url, request_url, headers, hunks)
            text = self._json_hunks_to_text(hunks)

        if complete:
            # Converted GitLab API diffs gain headers, so check the final size too.
            if len(text.encode()) > MAX_FULL_PATCH_CONTENT_LENGTH:
                raise ToolError(
                    f"Patch from {patch_url} exceeds the {MAX_FULL_PATCH_CONTENT_LENGTH} byte limit"
                )
            if not _PATCH_CONTENT_RE.search(text):
                raise ToolError(f"Content fetched from {patch_url} does not look like a patch")
            return StringToolOutput(result=text)
        max_length = self.max_content_length or MAX_PATCH_CONTENT_LENGTH
        return StringToolOutput(result=self._truncate(text, max_length))

    @staticmethod
    async def _ensure_diff_matches_commit_stats(
        patch_url: str, request_url: str, headers: dict[str, str], hunks: list[dict]
    ) -> None:
        """Reject diffs that GitLab cut short at its instance-wide diff limits.

        Once a commit exceeds those limits, GitLab stops listing files without
        any marker, so compare the diff with the commit's line statistics.
        """
        commit_url = urlparse(request_url)._replace(query="").geturl().removesuffix("/diff")
        with tool_error_context(
            f"Failed to verify that the patch from {patch_url} is complete",
            patch_url=patch_url,
            request_url=commit_url,
        ):
            async with (
                aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session,
                aiohttp_get_with_retries(
                    session, commit_url, headers=headers, allow_redirects="PRIVATE-TOKEN" not in headers
                ) as response,
            ):
                response.raise_for_status()
                stats = (await response.json())["stats"]
                expected = (int(stats["additions"]), int(stats["deletions"]))
        lines = [line for hunk in hunks for line in (hunk["diff"] or "").splitlines()]
        actual = (
            sum(line.startswith("+") for line in lines),
            sum(line.startswith("-") for line in lines),
        )
        if actual != expected:
            raise ToolError(
                f"GitLab returned an incomplete diff for {patch_url}: the commit adds {expected[0]} and "
                f"removes {expected[1]} lines, but the diff adds {actual[0]} and removes {actual[1]}"
            )

    @staticmethod
    async def _read_limited(response: aiohttp.ClientResponse) -> tuple[str, bool]:
        """Read at most MAX_FULL_PATCH_CONTENT_LENGTH bytes; report whether the body was larger."""
        limit = MAX_FULL_PATCH_CONTENT_LENGTH
        if response.content_length is not None and response.content_length > limit:
            return "", True
        body = bytearray()
        async for chunk in response.content.iter_chunked(64 * 1024):
            body.extend(chunk)
            if len(body) > limit:
                return "", True
        return body.decode(response.charset or "utf-8"), False

    @staticmethod
    def _ensure_complete_api_diff(patch_url: str, hunks: list[dict], other_page: str) -> None:
        if other_page:
            raise ToolError(
                f"Patch from {patch_url} spans multiple pages of more than {GITLAB_COMMIT_DIFF_PAGE_SIZE} "
                "changed files; refusing to return an incomplete diff"
            )
        omitted = [
            hunk["new_path"]
            for hunk in hunks
            if hunk.get("too_large")
            or hunk.get("collapsed")
            or (
                not hunk["diff"]
                and not any(hunk.get(flag) for flag in ("new_file", "deleted_file", "renamed_file"))
                and _api_mode_change(hunk) is None
            )
        ]
        if omitted:
            raise ToolError(
                f"GitLab omitted the diff of {', '.join(omitted)} in {patch_url}; "
                "refusing to return an incomplete patch"
            )
        binary = [hunk["new_path"] for hunk in hunks if (hunk.get("diff") or "").startswith("Binary files ")]
        if binary:
            raise ToolError(
                f"Patch from {patch_url} changes binary files ({', '.join(binary)}), "
                "which cannot be represented as a text patch"
            )


class GetPatchFromUrlFullTool(GetPatchFromUrlTool):
    name = "get_patch_from_url_full"
    description = """
    Fetches complete patch/diff content from a URL for deterministic patch application.
    Fails instead of returning truncated, incomplete or non-patch content.
    """
    max_content_length = None


class FetchGitlabMrNotesInput(BaseModel):
    project: str = Field(description="GitLab project path (e.g. 'redhat/centos-stream/rpms/podman')")
    mr_iid: int = Field(description="Merge request IID within the project")


class FetchGitlabMrNotesTool(Tool[FetchGitlabMrNotesInput, ToolRunOptions, StringToolOutput]):
    """
    Tool to fetch comments/notes from a GitLab merge request.
    This is useful for finding OSCI test results posted as comments
    on merge requests with titles like "Results for pipeline ...".
    """

    name = "fetch_gitlab_mr_notes"  # type: ignore
    timeout = 120
    description = (  # type: ignore
        "Fetch comments/notes from a GitLab merge request. "
        "Returns JSON with a list of notes including author, body, and creation date. "
        "Use this to find OSCI test results posted as comments on merge requests."
    )
    input_schema = FetchGitlabMrNotesInput  # type: ignore

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        input: FetchGitlabMrNotesInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> StringToolOutput:
        encoded_project = quote(input.project, safe="")
        url = f"https://gitlab.com/api/v4/projects/{encoded_project}/merge_requests/{input.mr_iid}/notes"
        headers = gitlab_headers(url)
        logger.info("Fetching MR notes from %s", url)

        try:
            async with (
                aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session,
                aiohttp_get_with_retries(
                    session,
                    url,
                    headers=headers,
                    params={
                        "per_page": "100",
                        "sort": "desc",
                        "order_by": "created_at",
                    },
                ) as response,
            ):
                if response.status != 200:
                    text = await response.text()
                    logger.error(
                        "Failed to fetch MR notes (HTTP %d): %s",
                        response.status,
                        text,
                    )
                    return StringToolOutput(
                        result=f"Failed to fetch notes for MR !{input.mr_iid} "
                        f"in {input.project} (HTTP {response.status}): {text}"
                    )

                notes = await response.json()

            result = [
                {
                    "id": note.get("id"),
                    "author": note.get("author", {}).get("name", "Unknown"),
                    "body": note["body"],
                    "created_at": note.get("created_at"),
                    "system": note.get("system", False),
                }
                for note in notes
            ]

            return StringToolOutput(result=json.dumps(result, indent=2))

        except (aiohttp.ClientError, TimeoutError) as e:
            # Here we handle ClientError as ToolError, because client error
            # signals networking issues which should be flagged (DNS resolution failure, timeouts etc)
            raise ToolErrorWithContext(
                f"Failed to fetch MR notes for !{input.mr_iid} in {input.project}",
                cause=e,
                additional_context=make_additional_context(
                    project=input.project,
                    mr_iid=input.mr_iid,
                    exception=f"{type(e).__name__}: {e}",
                ),
            ) from e
        except Exception as e:
            logger.error("Error fetching GitLab MR notes: %s", e)
            return StringToolOutput(result=f"Error fetching GitLab MR notes: {e}")


class SearchGitlabProjectMrsToolInput(BaseModel):
    project: str = Field(description="GitLab project path (e.g. 'redhat/rhel/rpms/podman')")
    search: str | None = Field(
        default=None,
        description="Search string to match against merge requests (e.g. a JIRA issue key); "
        "omit to list MRs using only the other filters",
    )
    state: str | None = Field(
        default=None,
        description="Filter MRs by state: 'opened', 'closed', 'merged', or null for all",
    )
    label: str | None = Field(
        default=None,
        description="Only return MRs carrying this label (e.g. 'mr_testing_analyzed')",
    )
    exclude_drafts: bool = Field(default=False, description="Exclude draft/WIP merge requests")


class SearchGitlabProjectMrsTool(
    Tool[
        SearchGitlabProjectMrsToolInput,
        ToolRunOptions,
        JSONToolOutput[list[dict[str, Any]]],
    ]
):
    name = "search_gitlab_project_mrs"
    timeout = 120
    description = """
    Searches for merge requests in a GitLab project matching a search string
    (typically a JIRA issue key), optionally filtered by state, label, and
    draft status. Newest first. Returns a list of matching MRs with their
    project, iid, url, title, description, state, and merged_at timestamp.
    """
    input_schema = SearchGitlabProjectMrsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: SearchGitlabProjectMrsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[dict[str, Any]]]:
        project = tool_input.project
        search = tool_input.search
        state = tool_input.state

        logger.info(
            "Searching MRs for %s in %s (state=%s, label=%s)", search, project, state, tool_input.label
        )

        with tool_error_context(
            f"Failed to search MRs in {project}",
            project=project,
            search=search,
            state=state,
        ):
            async with aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session:
                results = await search_gitlab_project_mrs(
                    project,
                    search,
                    state=state,
                    label=tool_input.label,
                    exclude_drafts=tool_input.exclude_drafts,
                    session=session,
                )

        logger.info("Found %d MR(s) for %s in %s", len(results), search, project)
        return JSONToolOutput(result=results)


class ListProjectMergeRequestsToolInput(BaseModel):
    project: str = Field(description="Full GitLab project path (e.g. 'redhat/centos-stream/rpms/bash')")
    state: str | None = Field(
        default="opened",
        description="Filter by state: 'opened', 'closed', 'merged', or None for all",
    )
    target_branch: str | None = Field(
        default=None,
        description="Filter by target branch (e.g. 'c10s')",
    )
    labels: list[str] | None = Field(
        default=None,
        description="Filter by labels (all must be present)",
    )
    author_username: str | None = Field(
        default=None,
        description="Filter by MR author username",
    )
    order_by: str = Field(
        default="created_at",
        description="Order by field: 'created_at' or 'updated_at'",
    )
    sort: str = Field(default="asc", description="Sort direction: 'asc' or 'desc'")
    page: int = Field(default=1, ge=1, description="One-based result page; increase to fetch later pages")


class ListProjectMergeRequestsTool(
    Tool[
        ListProjectMergeRequestsToolInput,
        ToolRunOptions,
        JSONToolOutput[list[dict[str, Any]]],
    ]
):
    name = "list_project_merge_requests"
    timeout = 120
    description = """
    Lists merge requests for a GitLab project with filtering by state,
    target branch, labels, and author. Returns MRs sorted by creation date
    (ascending by default, i.e. oldest first). Returns up to 100 MRs per page;
    increase the page input to fetch subsequent results.
    """
    input_schema = ListProjectMergeRequestsToolInput

    def _create_emitter(self) -> Emitter:
        return Emitter.root().child(
            namespace=["tool", "gitlab", self.name],
            creator=self,
        )

    async def _run(
        self,
        tool_input: ListProjectMergeRequestsToolInput,
        options: ToolRunOptions | None,
        context: RunContext,
    ) -> JSONToolOutput[list[dict[str, Any]]]:
        encoded_project = quote(tool_input.project, safe="")
        url = f"https://gitlab.com/api/v4/projects/{encoded_project}/merge_requests"

        params: dict[str, str] = {
            "order_by": tool_input.order_by,
            "sort": tool_input.sort,
            "per_page": str(GITLAB_MR_PAGE_SIZE),
            "page": str(tool_input.page),
        }
        if tool_input.state is not None:
            params["state"] = tool_input.state
        if tool_input.target_branch is not None:
            params["target_branch"] = tool_input.target_branch
        if tool_input.labels:
            params["labels"] = ",".join(tool_input.labels)
        if tool_input.author_username is not None:
            params["author_username"] = tool_input.author_username

        headers = gitlab_headers(f"https://gitlab.com/{tool_input.project}")
        logger.info(
            "Listing MRs for project %s (state=%s, target=%s, labels=%s, author=%s)",
            tool_input.project,
            tool_input.state,
            tool_input.target_branch,
            tool_input.labels,
            tool_input.author_username,
        )

        with tool_error_context(
            f"Failed to list MRs for {tool_input.project}",
            project=tool_input.project,
            state=tool_input.state,
            target_branch=tool_input.target_branch,
            labels=str(tool_input.labels),
            author_username=tool_input.author_username,
        ):
            async with (
                aiohttp.ClientSession(timeout=AIOHTTP_TIMEOUT) as session,
                aiohttp_get_with_retries(session, url, headers=headers, params=params) as response,
            ):
                response.raise_for_status()
                data = await response.json()

            results = [
                {
                    "iid": mr["iid"],
                    "url": mr["web_url"],
                    "title": mr["title"],
                    "description": mr.get("description", ""),
                    "state": mr["state"],
                    "source_branch": mr.get("source_branch", ""),
                    "source_project_id": mr.get("source_project_id"),
                    "sha": mr.get("sha"),
                    "target_branch": mr.get("target_branch", ""),
                    "author": mr.get("author", {}).get("username", ""),
                    "created_at": mr.get("created_at"),
                    "labels": mr.get("labels", []),
                }
                for mr in data
            ]

        logger.info("Found %d MR(s) for project %s", len(results), tool_input.project)
        return JSONToolOutput(result=results)
