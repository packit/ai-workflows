import logging
import re
from pathlib import Path
from textwrap import dedent

from beeai_framework.memory import UnconstrainedMemory
from beeai_framework.tools import Tool, ToolError
from pydantic import BaseModel, Field

from ymir.agents.cve_applicability_agent import build_applicability_prompt, create_applicability_agent
from ymir.agents.reasoning_agent import ReasoningAgent
from ymir.agents.rebase_consolidation import build_siblings_jql
from ymir.agents.utils import (
    get_agent_execution_config,
    get_chat_model,
    get_tool_call_checker_config,
    is_reasoning_enabled,
    run_tool,
)
from ymir.common.brew import (
    InvalidDependencyDataError,
    PermanentValidationError,
    TransientInfrastructureError,
    check_build_in_buildroot,
    resolve_brew_build,
)
from ymir.common.config import load_rhel_config
from ymir.common.constants import FIXED_IN_BUILD_CUSTOM_FIELD, JiraLabels
from ymir.common.cve import extract_cve_ids
from ymir.common.models import (
    ApplicabilityResult,
    ConsolidatedIssue,
    CVEEligibilityResult,
    DeliveryMode,
    RebuildData,
    Resolution,
    TriageEligibility,
)
from ymir.common.version_utils import get_inherited_dependency_fix_version

logger = logging.getLogger(__name__)


def _jira_issue_not_accessible(error: Exception) -> bool:
    """Return whether a Jira tool error means the issue is missing or forbidden."""
    for exc in (error, getattr(error, "cause", None), error.__cause__):
        if getattr(exc, "status", None) in (403, 404, 410):
            return True
    context = getattr(error, "context", None)
    additional = context.get("additional_context") if isinstance(context, dict) else None
    exception_text = str(additional.get("exception", "")) if isinstance(additional, dict) else ""
    return bool(re.search(r"ClientResponseError: (403|404|410)\b", exception_text))


def build_rebuild_siblings_jql(
    issue_key: str,
    component: str,
    fix_version: str,
    downstream_component: str | None = None,
) -> str:
    """Build JQL query to find rebuild sibling candidates."""
    return build_siblings_jql(
        issue_key=issue_key,
        component=component,
        fix_version=fix_version,
        excluded_labels=[
            JiraLabels.TRIAGED_NOT_AFFECTED.value,
            JiraLabels.TRIAGED_ALREADY_FIXED.value,
            JiraLabels.TRIAGED_NOT_DIRECTLY_VULNERABLE.value,
            JiraLabels.TRIAGED_BACKPORT.value,
            JiraLabels.TRIAGED_REBASE.value,
            *JiraLabels.deferred_triage_labels(),
            # Triage-only issues stop at triage whatever the outcome, so an
            # unresolved one must not be pulled into a neighbour's rebuild.
            JiraLabels.TRIAGE_ONLY.value,
        ],
        downstream_component=downstream_component,
    )


class SiblingRebuildAnalysis(BaseModel):
    """LLM output schema for analyzing whether a sibling issue is a dependency rebuild."""

    include_in_rebuild: bool = Field(
        description="True if this sibling should be included in the current rebuild MR: "
        "it requires a dependency rebuild (no source code changes needed) AND the dependency "
        "fix has already shipped ('Fixed in Build' set and not dropped/rejected). "
        "False for any other reason: not a dependency rebuild, or dependency fix not yet shipped."
    )
    dependency_issue: str | None = Field(
        default=None,
        description="Jira issue key of the dependency that needs to be rebuilt against",
    )
    dependency_component: str | None = Field(
        default=None,
        description="Component name of the dependency (e.g. 'golang', 'openssl')",
    )
    cve_id: str | None = Field(
        default=None,
        description="CVE identifier(s) from the issue summary (e.g. 'CVE-2024-1234'); "
        "include ALL CVE IDs when the issue covers multiple CVEs",
    )


async def find_rebuild_siblings(
    jira_issue: str,
    rebuild_data: RebuildData,
    available_tools: list[Tool],
    local_clone: Path | None = None,
    unpacked_sources: Path | None = None,
    target_branch: str | None = None,
    downstream_component: str | None = None,
) -> tuple[list[ConsolidatedIssue], str]:
    """
    Find sibling Jira issues that can share a single rebuild MR.

    Searches for other issues against the same package and fix_version,
    then uses an LLM to verify each is a dependency rebuild whose dependency fix has already shipped.
    When source clone paths are provided, runs a CVE applicability check per
    sibling and excludes those whose CVE doesn't affect the package.

    Returns (consolidated_issues, summary_text).
    """
    if not rebuild_data.fix_version:
        logger.info(f"No fix_version for {jira_issue}, skipping consolidation")
        return [], ""

    try:
        jql = build_rebuild_siblings_jql(
            issue_key=jira_issue,
            component=rebuild_data.package,
            fix_version=rebuild_data.fix_version,
            downstream_component=downstream_component,
        )
        candidates = await run_tool(
            "search_jira_issues",
            available_tools=available_tools,
            jql=jql,
            fields=["key", "summary"],
            max_results=50,
        )
    except Exception as e:
        logger.warning(f"Failed to find rebuild siblings for {jira_issue}: {e}")
        return [], ""

    if not candidates:
        return [], ""

    logger.info(f"Analyzing {len(candidates)} sibling candidates for {jira_issue}")

    inherited_dependency_fix_version = None
    try:
        inherited_dependency_fix_version = get_inherited_dependency_fix_version(
            rebuild_data.fix_version, await load_rhel_config()
        )
    except Exception as error:
        logger.warning("Could not determine inherited dependency fix version: %s", error)

    analysis_tools = [t for t in available_tools if t.name in ["get_jira_details", "search_jira_issues"]]
    consolidated: list[ConsolidatedIssue] = []
    summary_lines: list[str] = []

    for candidate in candidates:
        candidate_key = candidate.get("key", "")
        try:
            eligibility_result = CVEEligibilityResult.model_validate(
                await run_tool(
                    "check_cve_triage_eligibility",
                    available_tools=available_tools,
                    issue_key=candidate_key,
                )
            )
            if eligibility_result.eligibility != TriageEligibility.IMMEDIATELY:
                logger.info(f"Sibling {candidate_key} not eligible: {eligibility_result.reason}")
                summary_lines.append(
                    f"* {candidate_key} — excluded (not eligible: {eligibility_result.reason})"
                )
                continue
        except Exception as e:
            logger.warning(f"Failed to check eligibility for sibling {candidate_key}: {e}")
            summary_lines.append(f"* {candidate_key} — excluded (eligibility check failed)")
            continue

        try:
            analysis_agent = ReasoningAgent(
                name="SiblingRebuildAnalyzer",
                llm=get_chat_model(),
                unconstrained=is_reasoning_enabled(),
                tool_call_checker=get_tool_call_checker_config(),
                tools=analysis_tools,
                memory=UnconstrainedMemory(),
            )
            prompt = _build_sibling_analysis_prompt(
                candidate_key=candidate_key,
                jira_issue=jira_issue,
                package=rebuild_data.package,
                dependency_component=rebuild_data.dependency_component,
                inherited_dependency_fix_version=inherited_dependency_fix_version,
            )
            response = await analysis_agent.run(
                prompt,
                expected_output=SiblingRebuildAnalysis,
                **get_agent_execution_config(),
            )
            analysis = SiblingRebuildAnalysis.model_validate_json(response.last_message.text)

            if analysis.include_in_rebuild:
                logger.info(
                    f"Sibling {candidate_key}: dependency fix shipped, including in rebuild "
                    f"(dependency: {analysis.dependency_component})"
                )
                cve_id = extract_cve_ids(candidate.get("fields", {}).get("summary"))

                if (
                    local_clone
                    and unpacked_sources
                    and target_branch
                    and cve_id
                    and (
                        exclusion := await _check_sibling_applicability(
                            candidate_key=candidate_key,
                            cve_id=cve_id,
                            package=rebuild_data.package,
                            target_branch=target_branch,
                            dep_component=analysis.dependency_component,
                            dep_issue_key=analysis.dependency_issue,
                            local_clone=local_clone,
                            unpacked_sources=unpacked_sources,
                            available_tools=available_tools,
                        )
                    )
                ):
                    summary_lines.append(f"* {candidate_key} — excluded ({exclusion})")
                    continue

                if target_branch and analysis.dependency_issue and analysis.dependency_component:
                    try:
                        dep_details = await run_tool(
                            "get_jira_details",
                            available_tools=available_tools,
                            issue_key=analysis.dependency_issue,
                        )
                        fib = dep_details.get("fields", {}).get(FIXED_IN_BUILD_CUSTOM_FIELD)
                        if not isinstance(fib, str) or not fib.strip():
                            logger.warning(
                                "Sibling %s: dependency issue has no valid Fixed in Build", candidate_key
                            )
                            summary_lines.append(
                                f"* {candidate_key} — excluded (dependency has no valid Fixed in Build)"
                            )
                            continue
                        # fix_version is already normalized by run_triage_analysis
                        fib_build = await resolve_brew_build(fib)
                        if fib_build is None:
                            logger.warning(
                                "Sibling %s: dependency build %s was not found in Brew", candidate_key, fib
                            )
                            summary_lines.append(
                                f"* {candidate_key} — excluded (dependency build {fib} was not found in Brew)"
                            )
                            continue
                        if fib_build and not await check_build_in_buildroot(
                            target_branch,
                            analysis.dependency_component,
                            fib_build.nevr,
                            fix_version=rebuild_data.fix_version or "",
                        ):
                            logger.info(
                                f"Sibling {candidate_key}: dependency {analysis.dependency_component} "
                                f"({fib}) not yet in {target_branch} buildroot"
                            )
                            summary_lines.append(
                                f"* {candidate_key} — excluded "
                                f"({analysis.dependency_component} not yet in buildroot)"
                            )
                            continue
                    except InvalidDependencyDataError as e:
                        logger.warning(f"Sibling {candidate_key}: mismatched dependency metadata: {e}")
                        summary_lines.append(
                            f"* {candidate_key} — excluded "
                            f"(mismatched dependency metadata for {analysis.dependency_component})"
                        )
                        continue
                    except PermanentValidationError as e:
                        logger.warning("Sibling %s: invalid dependency build: %s", candidate_key, e)
                        summary_lines.append(
                            f"* {candidate_key} — excluded (invalid dependency build metadata)"
                        )
                        continue
                    except TransientInfrastructureError:
                        raise
                    except ToolError as e:
                        if _jira_issue_not_accessible(e):
                            logger.warning(
                                "Sibling %s dependency issue is not accessible: %s", candidate_key, e
                            )
                            summary_lines.append(
                                f"* {candidate_key} — excluded (dependency issue not accessible)"
                            )
                            continue
                        raise TransientInfrastructureError(
                            f"Sibling {candidate_key} dependency verification failed: {e}"
                        ) from e
                    except (ConnectionError, OSError, TimeoutError) as e:
                        raise TransientInfrastructureError(
                            f"Sibling {candidate_key} dependency verification failed: {e}"
                        ) from e
                    except Exception:
                        logger.exception("Buildroot check failed for sibling %s", candidate_key)
                        summary_lines.append(f"* {candidate_key} — excluded (dependency verification failed)")
                        continue

                dep_parts = []
                if analysis.dependency_component:
                    dep_parts.append(analysis.dependency_component)
                if analysis.dependency_issue:
                    dep_parts.append(analysis.dependency_issue)
                dep_info = f" (dependency: {', '.join(dep_parts)})" if dep_parts else ""
                cve_info = f" [{cve_id}]" if cve_id else ""
                summary_lines.append(f"* {candidate_key}{cve_info}{dep_info} — included")
                consolidated.append(
                    ConsolidatedIssue(
                        issue_key=candidate_key,
                        cve_id=cve_id,
                        dependency_issue=analysis.dependency_issue,
                        dependency_component=analysis.dependency_component,
                    )
                )
            else:
                logger.info(
                    f"Sibling {candidate_key}: dependency fix not shipped yet or not a dependency rebuild"
                )
                summary_lines.append(
                    f"* {candidate_key} — excluded (dependency fix not shipped or not a dependency rebuild)"
                )
        except TransientInfrastructureError:
            raise
        except Exception as e:
            logger.warning(f"Failed to analyze sibling {candidate_key}: {e}")
            summary_lines.append(f"* {candidate_key} — excluded (analysis failed)")

    if consolidated:
        logger.info(f"Consolidated {len(consolidated)} sibling(s) into rebuild for {jira_issue}")

    return consolidated, "\n".join(summary_lines)


def _build_sibling_analysis_prompt(
    candidate_key: str,
    jira_issue: str,
    package: str,
    dependency_component: str | None,
    inherited_dependency_fix_version: str | None = None,
) -> str:
    dep_context = f" against updated dependency '{dependency_component}'" if dependency_component else ""
    inherited_exception = ""
    if inherited_dependency_fix_version:
        inherited_exception = (
            "\n             - Exception: a dependency issue with fixVersion "
            f"{inherited_dependency_fix_version} is valid when this is a Y-stream ticket "
            "that inherits that previous minor's fix."
        )
    return dedent(f"""\
        Analyze Jira issue {candidate_key} to determine if it requires
        a dependency rebuild.

        Context: Package '{package}' has issue {jira_issue} which requires
        a rebuild{dep_context}. We are checking if sibling issue
        {candidate_key} also requires a dependency rebuild.

        Steps:
        1. Use get_jira_details to examine issue {candidate_key}
        2. Determine if this issue requires the package to be rebuilt
           against an updated dependency (no source code changes needed
           for the package itself). If not, set include_in_rebuild=false.
        3. If yes, find the dependency issue:
           - Check issuelinks for linked issues with a different
             component than '{package}'
            - Whether found via issuelinks or search_jira_issues, the
              dependency issue MUST have the same fixVersion stream as
              {candidate_key} (same major.minor).
              {inherited_exception}
            - If not found via issuelinks, extract the CVE ID from
              the summary and use search_jira_issues with JQL:
              project = RHEL AND summary ~ "<CVE-ID>" \
        AND component != "{package}"
             If multiple results are returned, pick only the one
             matching the same stream. Never use a tracker from a
             different stream (e.g. rhel-10.0.z for a rhel-10.3 issue).
           - If no matching CVE tracker found, look for a rebase/update
             ticket on the dependency component with a matching
             fixVersion that includes the CVE fix. Only use it if you
             are certain the rebase resolves the CVE.
           - If no dependency ticket can be found for the correct
             stream, set include_in_rebuild=false.
        4. Once you find the dependency issue (with matching fixVersion),
           use get_jira_details on it and thoroughly verify it was
           actually fixed:
           - Check if 'Fixed in Build' field is set (non-null/non-empty)
           - Check the issue status and resolution — if the dependency
             issue was Closed/Done with resolution like 'NOTABUG',
             'WONTFIX', 'DUPLICATE', 'CANTFIX', or 'DROPPED',
             the fix was never actually built and the rebuild is
             not needed
           - Only consider the dependency as fixed if it has
             'Fixed in Build' set AND was not dropped/rejected
        5. Set include_in_rebuild=true ONLY if the dependency was
           genuinely fixed (has 'Fixed in Build' and was not
           dropped/rejected)
        6. Extract CVE ID(s) from the issue summary (e.g. CVE-2024-1234).
           Note: the summary may contain multiple CVE IDs — include all of them.

        Return your analysis as JSON.""")


async def _check_sibling_applicability(
    *,
    candidate_key: str,
    cve_id: str,
    package: str,
    target_branch: str,
    dep_component: str | None,
    dep_issue_key: str | None,
    local_clone: Path,
    unpacked_sources: Path,
    available_tools: list[Tool],
) -> str | None:
    """Run CVE applicability check for a sibling issue.

    Returns None if the sibling is affected and should be included in the
    rebuild, or a human-readable exclusion reason otherwise (not affected, or
    affected only through a runtime shared library — such a sibling must keep
    its own triage so it can be resolved as not-directly-vulnerable instead
    of being stamped as rebuilt).
    """
    logger.info(f"Running applicability check for sibling {candidate_key} ({cve_id})")
    try:
        local_tool_options = {"working_directory": local_clone}
        agent = create_applicability_agent(available_tools, local_tool_options)
        prompt = build_applicability_prompt(
            jira_issue=candidate_key,
            package=package,
            target_branch=target_branch,
            resolution=Resolution.REBUILD,
            cve_id=cve_id,
            dep_component=dep_component,
            dep_issue_key=dep_issue_key,
            patch_files=[],
            unpacked_sources=unpacked_sources,
        )
        response = await agent.run(
            prompt,
            expected_output=ApplicabilityResult,
            **get_agent_execution_config(),
        )
        result = ApplicabilityResult.model_validate_json(response.last_message.text)

        if not result.is_affected:
            logger.info(f"Sibling {candidate_key} CVE not applicable: {result.justification_category}")
            return f"{cve_id} does not affect {package}"

        if (
            dep_component
            and result.delivery == DeliveryMode.RUNTIME_SHARED_LIBRARY
            and result.header_or_abi_exposure is not True
        ):
            # Including this sibling would stamp it TRIAGED_REBUILD and block
            # the not-directly-vulnerable resolution its own triage would
            # produce. Excluded siblings stay untriaged and eligible.
            logger.info(
                f"Sibling {candidate_key} consumes {dep_component} as a runtime shared "
                "library — excluding from rebuild"
            )
            return (
                f"{candidate_key} only links {dep_component} as a runtime shared library "
                "(not directly vulnerable)"
            )

        logger.info(f"Sibling {candidate_key} CVE confirmed applicable")
        return None
    except Exception as e:
        logger.warning(f"Applicability check failed for sibling {candidate_key}: {e}")
        return None
