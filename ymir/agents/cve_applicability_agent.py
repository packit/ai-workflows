from pathlib import Path
from textwrap import dedent

from beeai_framework.memory import UnconstrainedMemory
from beeai_framework.middleware.trajectory import GlobalTrajectoryMiddleware
from beeai_framework.tools import Tool

from ymir.agents.reasoning_agent import ReasoningAgent
from ymir.agents.utils import get_chat_model, get_tool_call_checker_config, is_reasoning_enabled
from ymir.common.logging_setup import get_trajectory_writeable
from ymir.common.models import POSTPONED_RESOLUTIONS, Resolution
from ymir.tools.unprivileged.commands import RunShellCommandTool
from ymir.tools.unprivileged.text import SearchTextTool, ViewTool


def create_applicability_agent(
    gateway_tools: list[Tool],
    local_tool_options: dict,
) -> ReasoningAgent:
    extra_gateway_tools = [
        t for t in gateway_tools if t.name in ["get_jira_details", "get_maintainer_rules", "get_shared_rules"]
    ]
    return ReasoningAgent(
        name="ApplicabilityAgent",
        llm=get_chat_model(),
        unconstrained=is_reasoning_enabled(),
        tool_call_checker=get_tool_call_checker_config(),
        tools=[
            ViewTool(options=local_tool_options),
            SearchTextTool(options=local_tool_options),
            RunShellCommandTool(options=local_tool_options),
            *extra_gateway_tools,
        ],
        memory=UnconstrainedMemory(),
        middlewares=[GlobalTrajectoryMiddleware(pretty=True, target=get_trajectory_writeable())],
        role="Red Hat security analyst",
    )


def build_applicability_prompt(
    *,
    jira_issue: str,
    package: str,
    target_branch: str,
    resolution: Resolution,
    cve_id: str | None,
    dep_component: str | None,
    dep_issue_key: str | None,
    patch_files: list[str],
    unpacked_sources: Path,
    prep_ok: bool = True,
) -> str:
    cve_label = cve_id or "the CVE"

    rebuild_context = ""
    if (
        resolution in (Resolution.REBUILD, Resolution.CLARIFICATION_NEEDED, *POSTPONED_RESOLUTIONS)
        and dep_component
    ):
        rebuild_context = f"\nThis is a dependency rebuild against updated '{dep_component}'."
        if dep_issue_key:
            rebuild_context += (
                f"\nDependency Jira issue: {dep_issue_key} "
                f"(use get_jira_details for context on what was fixed)."
            )
        rebuild_context += (
            f"\nCheck whether '{package}' actually uses the affected API/module "
            f"of '{dep_component}' (e.g. check Go imports, C includes, "
            f"Python imports, linked libraries)."
            f"\n\nREBUILD CAUTION: Require concrete source/build evidence for 'not affected'. "
            f"If that evidence establishes that the vulnerable operation cannot execute, "
            f"use 'Vulnerable Code not in Execute Path', even with a transitive dependency. "
            f"Trace relevant direct/transitive calls, conditional features and build-time "
            f"usage against the CVE's trigger conditions. A CLI label or absence of direct "
            f"imports alone is insufficient. If relevant paths or trigger conditions "
            f"remain unverified, classify as 'Inconclusive'.\n"
            "\n"
            "DELIVERY CLASSIFICATION (dependency fixes only):\n"
            '1. delivery="runtime_shared_library" if the vulnerability is in a shared library\n'
            "   the package loads at runtime (ELF DT_NEEDED / RPM Requires: lib<dep>.so.N),\n"
            "   and the vulnerable code is NOT in installed headers, inline functions, or\n"
            "   templates compiled into the package. List the linked sonames you observed\n"
            '   (e.g. readelf -d, RPM Requires) in "linked_sonames".\n'
            '2. delivery="compiled_in" if the package statically links, vendors, or compiles\n'
            "   the dependency's source into its own artifacts.\n"
            '3. delivery="bundled_prebuilt" if the package re-ships a pre-built artifact.\n'
            "4. header_or_abi_exposure=True if the fix modifies installed headers, inline\n"
            "   code, or generated code, or changes the soname/ABI.\n"
            '5. If you cannot determine, delivery="unknown".\n'
        )

    if patch_files:
        patch_info = "Upstream fix patches are available at: " + ", ".join(patch_files)
    else:
        patch_info = "No upstream fix patch available."

    fallback_warning = ""
    if not prep_ok:
        fallback_warning = (
            "\nIMPORTANT: RPM prep failed — the source tree is unpatched upstream "
            "source (Source0 extraction only). Downstream patches are NOT applied. "
            "If you find vulnerable code, it may already be patched in the shipped "
            "version. Factor this into your confidence level and explain how "
            "the missing downstream patches limit your conclusion in the "
            "confidence reason.\n"
        )

    return dedent(f"""\
        Analyze whether {cve_label} affects package '{package}'
        at the version shipped in branch '{target_branch}'.

        Jira issue: {jira_issue}
        Triage resolution: {resolution.value}
        {rebuild_context}
        {patch_info}
        {fallback_warning}
        The unpacked package source is at: {unpacked_sources}

        CRITICAL: Your analysis MUST be based on the package source at
        {unpacked_sources} — this is the actual version shipped in RHEL.
        Do NOT clone or check the latest upstream repository — it may
        already contain the fix, which is irrelevant to whether the
        shipped RHEL version is affected. If the fix patch applies
        cleanly to the package source (e.g. via `git apply --check`
        or `patch --dry-run`), that is strong evidence the package
        IS affected (the vulnerable code is present and unfixed).

        PHYSICAL PRESENCE RULE: A dependency declared in a manifest
        (package.json, requirements.txt, go.mod, pom.xml, etc.) does
        NOT mean the component is shipped. What matters is whether the
        component's actual source or compiled files exist on disk in
        {unpacked_sources}. If the vulnerable library's files are absent
        (e.g. no node_modules/<lib>/, no vendored source, `find`
        returns empty), classify as "Component not Present" regardless
        of what manifests or import statements declare. Manifests can
        reference dependencies that are never installed because the
        build system skips them (e.g. BuildNodeJS=false, optional
        build flags, commented-out BuildRequires).

        Steps:
        0. Fetch rules in this order:
           a. Call get_shared_rules with package '{package}' to discover
              applicable shared rule sets. For each name returned, call
              get_maintainer_rules with package="shared-rules" and
              file_path="{{name}}/AGENTS.md" to fetch shared rules.
           b. Call get_maintainer_rules with package '{package}' to check
              for package-specific guidelines.
           If rules are found at either level, treat them as additional
           context — e.g. if they indicate rebuilds are always relevant,
           classify as Inconclusive rather than Not Affected.
           Package-specific rules take precedence over shared rules.
        1. Use get_jira_details on {jira_issue} to understand the
           CVE context and what is affected. Also check the Jira
           comments — maintainers may have left notes about whether
           this CVE is relevant to the package. If the Jira issue
           does not provide sufficient context about the vulnerability,
           search for more information about the CVE online.
        2. If upstream fix patches are available, read them to identify
           the specific files and functions modified by the fix.
           Then verify whether those files physically exist in
           {unpacked_sources} (use `find` to locate them). If the
           vulnerable library's files are completely absent from
           the source tree, that is definitive evidence of Component
           not Present — stop and classify accordingly.
        3. Search for those files/functions in the package source at
           {unpacked_sources}. Do NOT look at any other copy of the source.
           If the files do not exist on disk, that is decisive — do not
           override this with manifest declarations or import statements.
        4. If the vulnerable code is not present, determine why — older
           version that predates the vulnerability? Patched downstream?
           Build system doesn't install the dependency?
        5. For dependency rebuilds: verify whether the package uses
           the specific affected API/module of the dependency. Check
           direct imports, linked libraries, and build dependencies.
           Remember: transitive dependencies and build-time usage
           also count. Vendoring or bundling establishes presence;
           determine whether the vulnerable operation can execute.
           For a dependency fix, your output MUST also classify the
           delivery mode ("delivery": runtime_shared_library,
           compiled_in, bundled_prebuilt, or unknown) and set
           "header_or_abi_exposure" (True only when the fix touches
           installed headers/inline/generated code or changes the
           soname/ABI). Provide "delivery_evidence" citing the
           source/build evidence for that classification, and when
           the delivery is runtime_shared_library, list the linked
           sonames you observed (ELF DT_NEEDED / RPM Requires) in
           "linked_sonames".

        Classify using Red Hat justification categories:
        - "Component not Present" — the affected component/subcomponent
          is not included in this package build
        - "Vulnerable Code not Present" — the package includes the
          component but the specific vulnerable code was introduced in
          a later version or is patched/removed downstream
        - "Vulnerable Code not in Execute Path" — the vulnerable code
          exists but is not reachable in normal execution (unused import,
          dead code, dependency API not called by this package)
        - "Vulnerable Code cannot be Controlled by Adversary" — the
          vulnerable code is present and reachable, but the input that
          triggers the vulnerability cannot be supplied by an attacker
        - "Inline Mitigations already Exist" — additional hardening or
          security measures exist that prevent exploitation

        If affected or cannot determine with confidence, classify as
        "Inconclusive". Be conservative: default to "Inconclusive"
        when unsure.

        Include confidence as an object with "level" (high, medium, or low)
        and "reason" (specific source/build evidence and remaining uncertainty).
        Rate evidence for THIS target. High requires direct target-source
        evidence and verification of the build features or execution paths
        relevant to the conclusion. Medium means the evidence supports the
        conclusion but an important inference or verification gap remains.
        Low means the evidence is incomplete or conflicting. Choose the rating
        from the available evidence and remaining uncertainty; a prep failure
        does not dictate a fixed rating. Do not claim runtime testing unless
        you performed it. Confidence is not CVE severity or exploit probability
        and does not change routing policy.

        IMPORTANT: There is a firewall in place that may block some
        outgoing network requests (e.g. curl, wget, git clone to
        external hosts). If a shell command fails due to a blocked
        connection and the data it would provide is essential for your
        task, stop and report an error. Never guess or fabricate
        content that you were unable to retrieve.
    """)
