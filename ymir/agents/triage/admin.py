"""Submit triage requests and recover package coordination."""

import argparse
import asyncio
import json
import os
import sys
from uuid import uuid4

from ymir.agents.triage.analysis import TriageAnalysisRequest
from ymir.agents.triage.client import (
    CONTROL_QUEUE,
    TriageBucket,
    TriageIntent,
    connect_triage_ingress,
    submit_triage_admission,
    submit_triage_intent,
    triage_issue_workflow_id,
)
from ymir.agents.triage.package_coordination import recover_package_coordination
from ymir.agents.triage.publication import TriagePublicationRequest
from ymir.common.constants import JiraLabels


async def main(args: argparse.Namespace) -> None:
    client = await connect_triage_ingress()
    if args.command == "recover-coordination":
        queue = os.getenv("TEMPORAL_TRIAGE_CONTROL_QUEUE", CONTROL_QUEUE)
        print(json.dumps(await recover_package_coordination(client, queue), indent=2))
        return

    intent = TriageIntent(
        args.issue,
        args.request_id or f"manual:{uuid4()}",
        "user" if args.user_triggered else "retry",
        dry_run=args.dry_run,
        force_cve_triage=args.force_cve_triage,
        triage_only=args.triage_only,
        retry_label=JiraLabels.TRIAGE_ERRORED.value if args.retry_errored else None,
        bucket=TriageBucket(args.bucket),
    )
    if getattr(args, "wait_for_admission", False):
        request = TriagePublicationRequest(
            TriageAnalysisRequest(intent.issue.strip().upper(), {}, 1),
            intent.request_id,
            dry_run=intent.dry_run,
        )
        result = await submit_triage_admission(
            client, intent, receipt_workflow_id=request.receipt_workflow_id()
        )
    else:
        result = await submit_triage_intent(client, intent, wait=args.wait, retain_result=True)
    if getattr(args, "json", False):
        print(json.dumps(result))
        return
    if getattr(args, "wait_for_admission", False):
        print(result.get("detail") or result["status"])
        if result["status"] != "admitted":
            raise SystemExit(1)
        return
    if isinstance(result, str):
        print(f"{result} {intent.request_id} in {triage_issue_workflow_id(intent.issue)}")
    else:
        if result["output"] is not None:
            print(json.dumps(result["output"], indent=2))
        else:
            print(result["detail"] or result["status"], file=sys.stderr)
        if result["status"] in {"failed", "unstarted"} or (
            args.retry_errored and result["status"] == "skipped"
        ):
            raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="command", required=True)
    submit = actions.add_parser("submit")
    submit.add_argument("issue")
    submit.add_argument("--request-id")
    waits = submit.add_mutually_exclusive_group()
    waits.add_argument("--wait", action="store_true")
    waits.add_argument("--wait-for-admission", action="store_true")
    submit.add_argument("--json", action="store_true", help="Print the result as JSON")
    submit.add_argument("--dry-run", action="store_true")
    submit.add_argument("--force-cve-triage", action="store_true")
    submit.add_argument("--user-triggered", action="store_true")
    submit.add_argument("--triage-only", action="store_true")
    submit.add_argument("--bucket", choices=[bucket.value for bucket in TriageBucket], default="standard")
    submit.add_argument(
        "--retry-errored", action="store_true", help="Retry an issue marked ymir_triage_errored"
    )
    actions.add_parser("recover-coordination", help="Resubmit waiting package-stream issues from Jira")
    asyncio.run(main(parser.parse_args()))
