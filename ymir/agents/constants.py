import os
import re
from dataclasses import dataclass, field
from string import Template
from urllib.parse import quote

from ymir.common.constants import YMIR_COMMENT_MARKER

BRANCH_PREFIX = "automated-package-update"
ZSTREAM_TARGET_LABEL = "target::zstream"

JIRA_BROWSE_URL = "https://redhat.atlassian.net/browse/{issue}"

AGENT_WARNING = (
    "Warning: This is an AI-Generated contribution and may contain mistakes. "
    "Please carefully review the contributions made by AI agents.\n"
    "You can learn more about the Ymir project at https://ymir.pages.redhat.com/\n\n"
    "💬 *Have suggestions or complaints?* "
    "Please reach out to us on the [Slack forum #forum-ymir-package-automation|"
    "https://redhat.enterprise.slack.com/archives/C095699FLMR] "
    "where your feedback will be more visible than pinging us on individual issues."
)

# Built from the shared YMIR_COMMENT_MARKER so the producer's comment prefix and
# the sweep's parser can never drift. ``.template`` yields the raw marker string
# (with its ``$AGENT_TYPE`` placeholder intact) to splice into this template.
JIRA_COMMENT_TEMPLATE = Template(f"""{YMIR_COMMENT_MARKER.template}: \n\n$JIRA_COMMENT\n\n{AGENT_WARNING}""")


def trace_viewer_issue_url(jira_issue: str) -> str | None:
    """Build a trace viewer link when a trace viewer is configured."""
    viewer_url = os.getenv("TRACE_VIEWER_URL")
    if not viewer_url:
        return None

    viewer_url = viewer_url.rstrip("/")
    encoded_issue = quote(jira_issue, safe="")
    return f"{viewer_url}/#/issues/{encoded_issue}"


def trace_viewer_run_url(trace_id: str) -> str | None:
    """Link to a specific trace, including runs with no associated Jira issue."""
    viewer_url = os.getenv("TRACE_VIEWER_URL")
    if not viewer_url:
        return None
    return f"{viewer_url.rstrip('/')}/#/trace/_/{trace_id}"


I_AM_YMIR = "by Ymir, a Red Hat Enterprise Linux software maintenance AI agent."

# Captures a Jira resolution footer while retaining optional changelog-style
# indentation and bullet formatting for callers that append related footers.
RESOLVES_FOOTER_RE = re.compile(
    r"^(?P<prefix>\s*(?:[-*]\s*)?)(?P<tag>Resolves):\s*(?P<value>.*)$",
    re.IGNORECASE | re.MULTILINE,
)


def format_jira_links_for_mr(issues: str | list[str] | None) -> str:
    """Format Jira issue key(s) as browse links for an MR description.

    Prefer this over ``Resolves:`` in MR bodies so ``check_tickets`` is not
    tripped. Commit messages should still use ``Resolves:``.
    """
    if not issues:
        return ""
    keys = [issues] if isinstance(issues, str) else [k for k in issues if k]
    if not keys:
        return ""
    if len(keys) == 1:
        url = JIRA_BROWSE_URL.format(issue=keys[0])
        return f"Jira: [{keys[0]}]({url})\n"
    lines = ["### Resolved Jira Issues", ""]
    lines.extend(f"- [{k}]({JIRA_BROWSE_URL.format(issue=k)})" for k in keys)
    return "\n".join(lines) + "\n"


def strip_resolves_from_mr_text(text: str) -> str:
    """Remove ticket footer lines so they cannot leak into an MR body.

    Strips ``Resolves:``, ``Related:``, and ``Jira:`` lines (including the
    browse-link form and optional markdown list markers such as ``- Resolves:``).
    """
    if not text:
        return text
    filtered = [
        line
        for line in text.splitlines()
        if not re.match(r"^\s*([-*+]\s*)?(Resolves|Related|Jira)\s*:", line, re.IGNORECASE)
    ]
    # Collapse runs of blank lines left by removals
    result: list[str] = []
    prev_blank = False
    for line in filtered:
        blank = not line.strip()
        if blank and prev_blank:
            continue
        result.append(line)
        prev_blank = blank
    return "\n".join(result).strip("\n")


def format_zstream_branch_note(note: str | None, warning: str | None = None) -> str:
    result = f"> **Note:** {note}\n\n" if note else ""
    if warning:
        result += f"> **⚠️ Z-stream branch warning:** {warning}\n\n"
    return result


# mr_description_footer() emits "---\n\n<MR_FOOTER_MARKER>..."; use this to
# split that footer back off an existing MR body. Keep in sync with the footer
# built by mr_description_footer().
MR_FOOTER_MARKER = "> **⚠️ AI-Generated MR**"
_MR_FOOTER_RE = re.compile(
    r"\n---\s*\n(?=" + re.escape(MR_FOOTER_MARKER) + r")"
)

# Issue keys referenced anywhere in an MR body (used to rebuild the footer's
# trace links when an existing description is extended).
_JIRA_ISSUE_KEY_RE = re.compile(r"\bRHEL-\d+\b")


def strip_mr_footer(text: str) -> str:
    """Remove the trailing AI-generated MR footer built by mr_description_footer().

    Use when extending or embedding an existing MR description so the footer
    can be rebuilt (e.g. with an updated issue list) instead of duplicated.
    """
    if not text:
        return text
    return _MR_FOOTER_RE.split(text)[0].rstrip()


def mr_description_footer(
    package: str,
    jira_issues: str | list[str] | None = None,
    *,
    trace_url: str | None = None,
) -> str:
    """Build the shared MR footer, with optional run and issue trace links."""
    issues = [jira_issues] if isinstance(jira_issues, str) else jira_issues or []
    trace_links = [
        f"- [View all traces for {issue}]({url})"
        for issue in dict.fromkeys(issues)
        if issue and (url := trace_viewer_issue_url(issue))
    ]
    if trace_url:
        trace_links.insert(0, f"- [View this run's trace]({trace_url})")
    traces = "## Execution traces\n\n" + "\n".join(trace_links) + "\n\n" if trace_links else ""
    return (
        traces + "---\n"  # noqa: S608
        "\n"
        f"{MR_FOOTER_MARKER}: Created by Ymir AI assistant. AI may make mistakes, "
        "select incorrect patches, or miss dependencies. **Carefully review the changes. "
        "Human RHEL maintainer needs to approve this contribution before merging.**\n"
        ">\n"
        "> <ins>By merging this MR, you agree to follow "
        "the [Guidelines on Use of AI Generated Content]"
        "(https://source.redhat.com/departments/legal/legal_compliance_ethics/"
        "compliance_folder/appendix_1_to_policy_on_the_use_of_ai_technologypdf) "
        "and [Guidelines for Responsible Use of AI Code Assistants]"
        "(https://source.redhat.com/projects_and_programs/ai/wiki/"
        "code_assistants_guidelines_for_responsible_use_of_ai_code_assistants).</ins>\n"
        "\n"
        "## ✏️ Want to make changes to this MR?\n"
        "\n"
        "You can check out the source branch from the fork and push your changes directly.\n"
        "\n"
        "## 🔄 Retrigger Ymir\n"
        "\n"
        "If you'd like Ymir to run again on this issue (e.g. after fixing the rules or resolving "
        "a blocker), add the `ymir_todo` label to the Jira issue. "
        "See the [triggering docs](https://ymir.pages.redhat.com/docs/triggering/) for details.\n"
        "\n"
        "## 🔧 Customize Ymir's behavior for your package\n"
        "\n"
        "If there is anything that could be adjusted regarding Ymir's behavior "
        "and is specific to your package, you can submit an MR to "
        f"[gitlab.com/redhat/centos-stream/rules/{package}]"
        f"(https://gitlab.com/redhat/centos-stream/rules/{package}). "
        "See the [customization docs](https://ymir.pages.redhat.com/docs/customizations/) "
        "for details.\n"
        "\n"
        "## 📞 Questions or Issues?\n"
        "\n"
        "**Contact:** redhat-ymir-agent@redhat.com | "
        "**Slack Forum:** [#forum-ymir-package-automation]"
        "(https://redhat.enterprise.slack.com/archives/C095699FLMR) | "
        "**Report AI Issues:** [Jira](https://issues.redhat.com/) "
        "(project: Packit, component: jotnar) "
        "or [GitHub](https://github.com/packit/ai-workflows/issues)\n"
        "\n"
        "### 💡 Feedback Welcome\n"
        "\n"
        "If you have suggestions or complaints about the quality of this MR, "
        "please reach out to us on the [Slack forum]"
        "(https://redhat.enterprise.slack.com/archives/C095699FLMR) "
        "where your feedback will be more visible than pinging us on individual issues. "
        "Your feedback helps us continuously improve Ymir's capabilities and "
        "deliver better results.\n"
    )


@dataclass
class MrDescription:
    """An MR description split into its footer-free body and referenced issues.

    The single owner of the parse/extend/render cycle for descriptions that
    Ymir rewrites: ``parse()`` strips the AI footer from an existing MR body,
    ``extend()`` appends new sections and issues, and ``render()`` rebuilds
    the footer with the union of the issues. The footer format itself lives
    in ``mr_description_footer()``.
    """

    body: str = ""
    issues: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, raw: str) -> "MrDescription":
        """Split an existing MR description into body and referenced issues."""
        raw = raw or ""
        return cls(strip_mr_footer(raw), list(dict.fromkeys(_JIRA_ISSUE_KEY_RE.findall(raw))))

    def extend(self, additions: str, new_issues: list[str]) -> None:
        """Append new sections and merge their issue keys, preserving order."""
        if additions.strip():
            self.body += ("\n\n---\n\n" if self.body else "") + additions.rstrip()
        self.issues = list(dict.fromkeys([*self.issues, *new_issues]))

    def render(self, package: str, *, trace_url: str | None = None) -> str:
        """Rebuild the full description with a footer covering every issue."""
        return self.body + "\n\n" + mr_description_footer(package, self.issues, trace_url=trace_url)
