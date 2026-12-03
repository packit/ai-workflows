#!/usr/bin/env python3
"""Look up Jira issue status categories and RHEL components.

Runs INSIDE the mcp-gateway pod: error_list.py's JiraEnricher pipes this
file to `oc exec -i deployment/mcp-gateway -- python3 - <keys>`, so Jira
credentials stay in the cluster. Piping the local file (rather than
importing a module installed in the gateway image) keeps the executed code
in sync with the local checkout — no deployment skew.

Receives the issue keys as a JSON list in sys.argv[1] and prints
{key: {status, components}} for the keys Jira resolved, in pages of
BULK_PAGE_SIZE per bulkfetch request.

Deliberately simple — edge cases we intentionally do NOT handle:
* A moved issue (its key changed) is resolved by Jira but reported under
  its CURRENT key, so the requested key misses and the entry is treated
  as unknown: it stays visible and gets no components. Chasing moved keys
  one by one is not worth the complexity in a handful reporting script.
* Keys Jira cannot resolve (deleted, no permission) are simply absent —
  their entries stay visible.
"""

import json
import os
import sys

import requests

from ymir.common.base_utils import get_jira_auth_headers

BULK_PAGE_SIZE = 100


def extract(fields: dict) -> tuple[str | None, list[str]]:
    """Return the status-category key and component names of a Jira issue's fields."""
    category = ((fields.get("status") or {}).get("statusCategory") or {}).get("key")
    components = [c.get("name") for c in (fields.get("components") or []) if c.get("name")]
    return category, components


def main() -> None:
    keys = json.loads(sys.argv[1])
    base = os.environ["JIRA_URL"].rstrip("/") + "/rest/api/3/issue"
    headers = get_jira_auth_headers()
    result: dict[str, dict] = {}

    for i in range(0, len(keys), BULK_PAGE_SIZE):
        response = requests.post(
            base + "/bulkfetch",
            json={"issueIdsOrKeys": keys[i : i + BULK_PAGE_SIZE], "fields": ["status", "components"]},
            headers=headers,
            timeout=60,
        )
        response.raise_for_status()
        for issue in response.json().get("issues", []):
            category, components = extract(issue.get("fields") or {})
            if category or components:
                result[issue["key"]] = {"status": category, "components": components}

    print(json.dumps(result))


if __name__ == "__main__":
    main()
