# OpenShift Deployment

## Retrying failed tasks

Run `make retry-triage ISSUE=RHEL-12345` from this directory to submit a new
Temporal attempt for an issue marked `ymir_triage_errored`. Add `WAIT=true`
to wait for the result. The retry uses the regular triage eligibility checks.

Run `make show-error-list`, then `make requeue-error ERROR_ID=42` from this
directory. Historical triage failures are submitted to Temporal with a stable
request ID, retaining their triage-only and CVE override settings. The entry is
removed only after the workflow validates and admits the request. A skipped or
failed admission leaves the entry in place and reports the reason. If the issue
has changed buckets, use `SUSTAINING=true` or `--bucket standard` as appropriate.
If admission cannot be confirmed within the timeout, retry with the same error
ID and bucket; the previous decision is recovered without starting another run.
After a confirmed rejection, correct the issue and submit a fresh request with
`python3 scripts/requeue_error.py 42 --retry-generation 1`.
Keep that generation when retrying an uncertain response. The workflow manages
Jira labels after admission.

Other failures clear workflow-specific `ymir_*` labels through the MCP gateway
and return the saved task to its priority queue with attempts reset to zero.
Other Jira labels are preserved. Cleanup failure leaves the entry in
`error_list` without enqueueing it. If enqueueing fails after cleanup, the
labels have already been cleared. Retry the command using the same error ID.

`make show-error-list` hides entries whose Jira issue is closed (status
category Done). It looks up the statuses through the MCP gateway. If the lookup
fails, it prints a warning and shows every entry. Run
`make show-error-list INCLUDE_CLOSED=true` to include closed issues.

Successful workflows automatically clear matching failures from the newest
1,000 entries in `error_list`, matching the issue, workflow queue, and target
branch. Consolidated rebase and rebuild workflows scan once for the whole group.
Older entries remain available for inspection and manual requeueing. Dry-run
workflows leave the production error list alone.

Maintainer-triggered feedback remains opt-in with
`USER_TRIGGERED=true`. To preview without changing Jira or Valkey, run
`python3 scripts/requeue_error.py 42 --dry-run`. The script needs `oc` access
to Valkey and the triage controller or MCP gateway deployment, but no local Jira credentials.

## Agent container startup

The c9s and c10s agent images use catatonit as PID 1 to forward signals and reap
orphaned subprocesses. Agent Deployments specify the Python executable and
module in `args`, leaving the image entrypoint active. Setting `command` to
Python would bypass catatonit. Agents retain their persistent worker model.

## Deployment Location

Agents are deployed in the `jotnar-ymir--jotnar-ymir` project.
- **Console:** https://console-openshift-console.apps.prod-scale-spoke1-dc-rdu3.itup.redhat.com/k8s/cluster/projects/jotnar-ymir--jotnar-ymir
- **Project:** jotnar-ymir--jotnar-ymir

## Steps to deploy:

- Ensure secrets exist for the following values:

  `gitlab-env`:
  ```
  GITLAB_TOKEN
  ```

  `github-readonly-env`:
  ```
  GITHUB_READONLY_TOKEN
  ```

  **Important**: Use a fine-grained, expiring token with no access to private
  repositories and no additional repository permissions. Fine-grained tokens
  have read-only access to all public GitHub repositories, which is required
  because agents must inspect arbitrary public upstream projects. Do not use
  the classic `public_repo` scope: it grants write access to public repositories.
  It is used solely for rate limiting (5,000 req/hr vs 60 unauthenticated) when
  fetching upstream repository information.

  **Security**: The token is deployed **only to the MCP gateway**, not to agent pods.
  Agent processes have shell execution capabilities, so exposing secrets to them
  would create credential leakage risks via prompt injection. Instead, unprivileged
  tools in agents call privileged MCP tools (get_github_pull_request, get_github_compare)
  that run in the isolated MCP gateway process. The gateway has no shell execution,
  preventing token extraction. Sweep processes also have direct token access
  since they lack shell execution capabilities.

  `jira-env`:
  ```
  JIRA_TOKEN
  ```

  `redhat-ymir-agent-keytab`:
  ```
  oc create secret generic redhat-ymir-agent-keytab --from-file=redhat-ymir-agent.keytab
  ```

  `testing-farm-env`:
  ```
  TESTING_FARM_API_TOKEN
  ```

  `sentry-env`:
  ```
  SENTRY_DSN
  ```

  `api-env` (webhook secret for the API server):
  ```
  JIRA_WEBHOOK_SECRET
  ```

  `phoenix-db-env` (PostgreSQL credentials for Phoenix observability):
  ```bash
  oc create secret generic phoenix-db-env \
    --from-literal=POSTGRESQL_USER=phoenix \
    --from-literal=POSTGRESQL_PASSWORD=<generate-strong-password> \
    --from-literal=POSTGRESQL_DATABASE=phoenix
  ```

  Values of these secrets are documented in [README](https://github.com/packit/jotnar?tab=readme-ov-file#service-accounts--authentication).

- Create RHEL configuration ConfigMap manually:

  ```bash
  # Get rhel-config.json from Bitwarden (contains info about RHEL versions)
  # Then create ConfigMap:
  oc create configmap rhel-config --from-file=rhel-config.json
  ```

  The `rhel-config.json` file is stored in [jotnar](https://github.com/packit/jotnar) repo.

- Create Vertex AI secret:

  ```bash
  oc create secret generic vertex-key --from-file=jotnar-vertex-prod.json
  ```
  You can obtain the file from our bitwarden.

  For the sustaining bucket, create a second secret from that bucket's own
  service-account key (and set the matching `GOOGLE_VERTEX_PROJECT` in
  `configmap-chat-env-sustaining.yml`):

  ```bash
  oc create secret generic vertex-key-sustaining --from-file=jotnar-vertex-sustaining.json
  ```

- Verify the storage classes work on the cluster before deploying. The deployment
  uses **two** storage classes:

  | Storage class | Used by | PVC |
  |---|---|---|
  | `rh-restricted-nfs` | Phoenix runtime data, trace server data, MCP git repositories, valkey | `phoenix-data`, `trace-server-data`, `mcp-server-git-repos`, `valkey-data` |
  | `rh-restricted-iscsi` | Phoenix PostgreSQL database | `phoenix-db-data` |

  The default storage class shown by `oc get storageclass` may be blocked by an
  admission webhook that isn't visible in its description. Test both with
  throwaway PVCs first:

  ```bash
  # Test NFS
  oc apply -f - <<EOF
  apiVersion: v1
  kind: PersistentVolumeClaim
  metadata:
    name: test-nfs-pvc
  spec:
    storageClassName: rh-restricted-nfs
    accessModes: [ReadWriteOnce]
    resources:
      requests:
        storage: 1Mi
  EOF
  oc delete pvc test-nfs-pvc

  # Test iSCSI
  oc apply -f - <<EOF
  apiVersion: v1
  kind: PersistentVolumeClaim
  metadata:
    name: test-iscsi-pvc
  spec:
    storageClassName: rh-restricted-iscsi
    accessModes: [ReadWriteOnce]
    resources:
      requests:
        storage: 1Mi
  EOF
  oc delete pvc test-iscsi-pvc
  ```

  If the webhook rejects either, try a different storage class (the cluster may
  alias them, e.g. `netapp-nfs` / `netapp-iscsi`).

- Run the deployment script:

  ```bash
  # From the repository root
  make deploy

  # From openshift/
  cd openshift && make deploy
  ```

  The root Makefile delegates to `openshift/Makefile`, so `make deploy` works
  from either the repository root or `openshift/`. It reviews the changes,
  asks for confirmation, applies the local manifests, pushes a
  `deployed/<timestamp>` tag for the captured `upstream/main` commit, and
  prints the user-facing changes as a copy-ready News entry. Before
  confirmation, all `build-and-push-*` jobs in the `build-and-push` workflow
  for that commit must have succeeded. Release-note lookup failures warn and do
  not block the deployment.
  Answering `N` cancels without changing OpenShift or creating a tag.

  `make deploy` uses the `upstream` remote by default. To use another configured
  remote:

  ```bash
  make deploy REMOTE=origin
  ```

  The copy-ready News entry includes a placeholder for the website checkout
  path. Replace it with the local path to
  `ymir.pages.redhat.com/content/news/_index.md` when copying the entry.

  To review without deploying or creating a tag, use the Python CLI directly.
  The examples below assume the repository root; from `openshift/`, use
  `python3 scripts/deployment_release.py` instead.

  ```bash
  python3 openshift/scripts/deployment_release.py --remote origin deploy --dry-run
  ```

  `./openshift/deploy-oc.sh` is the low-level apply/import command; running it
  directly bypasses revision review, confirmation, changelog generation, and
  tag creation.

  The manifests reference images through local imagestream names (for example
  `mr-cleanup:prod`). The cluster resolves such short names to digest-pinned
  references only while an object is created or its image field changes; a
  short name stored in a workload spec is never resolved again and its pods
  fail with `ImagePullBackOff`. Two safeguards in `deploy-oc.sh` cover this:
  `import_image` waits until every tag of a freshly applied image stream
  references a digest of the requested tag generation and is still pullable
  from the source registry before the following workload manifests are
  applied, and after all manifests are applied the script verifies that every CronJob,
  Deployment, StatefulSet, and DaemonSet in the namespace (not only the ones
  from this repository) carries a fully-qualified image — the deployment
  fails loudly otherwise.

  Workloads without an `image.openshift.io/triggers` annotation (only a few
  Deployments have one) keep the digest pinned at deploy time until the next
  deploy re-resolves it; they do not follow later imagestream imports. To
  verify a CronJob on the cluster, use its manual run target (for example
  `make run-mr-cleanup` from `openshift/`): the created Job runs the image
  stored in the CronJob spec, exactly like a scheduled run. Note that
  `make run-mr-cleanup` from the repository root runs the container locally
  via compose instead and never touches the cluster.

  If the final image check fails, re-create the affected object so that
  admission resolves the short name again — re-applying an unchanged manifest
  is not enough because the image field does not change:

  ```bash
  oc delete cronjob mr-cleanup -n jotnar-ymir--jotnar-ymir
  oc apply -f openshift/cronjob-mr-cleanup.yml -n jotnar-ymir--jotnar-ymir
  ```

  Requirements:

  - Python 3.13, Git, and `make`; deployment also requires `oc` logged in to
    the target project and push access to the selected Git remote.
  - Build-status and release-note requests use the public `packit/ai-workflows`
    repository and are anonymous by default. If rate-limited, set:

    ```bash
    export GITHUB_TOKEN=<github-token>
    ```

  Deployment and dry runs require no tracked changes and an existing
  `deployed/*` tag on the selected remote; untracked files are ignored.
  Changelog-only runs need only the Git refs and GitHub API access.

  To print a changelog without deploying or creating a tag, use the full CLI:

  ```bash
  # From the repository root
  python3 openshift/scripts/deployment_release.py changelog deployed/20260910T100000Z
  ```

  The optional head argument defaults to `upstream/main` (or `<remote>/main`
  when `--remote` is overridden).

  `make changelog CHANGELOG_BASE="deployed/<timestamp>"` works from either
  directory. Set `REMOTE` for another configured remote:

  ```bash
  make changelog REMOTE=origin CHANGELOG_BASE="deployed/<timestamp>"
  ```

  After a successful deployment, follow the [change management
  process](../docs/change_management.md) to add its user-facing notes to
  the News page, share major changes in Slack, and prepare the monthly
  mailing-list digest.

### DNS CNAME route (ymir.redhat.com)

A dedicated Route (`route-trace-server-cname.yml`) accepts traffic for the
`ymir.redhat.com` CNAME.  The OpenShift router's default wildcard certificate
only covers `*.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com`, so a TLS certificate
for `ymir.redhat.com` must be stored in a Secret.  OpenShift Routes cannot
reference Secrets directly, so `deploy-oc.sh` automatically patches the
cert/key into the Route after each apply.

One-time Secret creation:

```bash
oc create secret tls ymir-cname-tls \
  --cert=ymir.redhat.com.crt --key=ymir.redhat.com.key
```

Subsequent deploys via `deploy-oc.sh` will read the cert/key from the
`ymir-cname-tls` Secret and patch the Route automatically.  If the Secret
does not exist yet, the patch is skipped with a warning.

## Konflux build token (konflux-bot-0) rotation

When `BUILD_BACKEND=konflux`, the MCP gateway authenticates to Konflux as the
`konflux-bot-0` ServiceAccount in `ymir-tenant` on `kflux-rhel-p01`. That token
is bound and **expires every 24h**, so it is rotated automatically by a CronJob
(`konflux-token-rotation`) that lives in the Konflux tenant tree
(`konflux-release-data`, synced by Argo) -- NOT in this repo. See that tenant's
`cronjobs/konflux-token-rotation-cronjob.yaml` for the mint side.

The CronJob mints a fresh token on `kflux-rhel-p01` and **pushes it into this
project** as the Opaque Secret `konflux-bot-0-token` (key `token`). The gateway
mounts that Secret at `KONFLUX_TOKEN_FILE` and reads it fresh per build, so
rotation needs no gateway restart.
The `ymir-tenant` rotation pod must reach the gateway cluster API on port
6443. Confirm this network path when moving the gateway to another cluster;
updating the push kubeconfig alone does not establish connectivity.

> `konflux-bot-0-token` is created and kept up to date by the CronJob -- do not
> create it by hand. `deploy-oc.sh` is apply-only (no `delete`, no `--prune`),
> so deploys never touch it.

### One-time bootstrap

Two credentials must be set up once (neither is in GitOps, like the other
secrets above). You need to be logged in to **both** clusters.

**1. Writer ServiceAccount in this project (gateway cluster).** Grants the
rotation CronJob permission to write only the `konflux-bot-0-token` Secret here:

```bash
oc apply -n jotnar-ymir--jotnar-ymir -f - <<EOF
apiVersion: v1
kind: ServiceAccount
metadata:
  name: konflux-token-writer
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: konflux-token-writer
rules:
  - apiGroups: [""]
    resources: ["secrets"]
    verbs: ["create"]
  - apiGroups: [""]
    resources: ["secrets"]
    resourceNames: ["konflux-bot-0-token"]
    verbs: ["get", "update", "patch"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: konflux-token-writer
subjects:
  - kind: ServiceAccount
    name: konflux-token-writer
    namespace: jotnar-ymir--jotnar-ymir
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: konflux-token-writer
---
apiVersion: v1
kind: Secret
metadata:
  name: konflux-token-writer-token
  annotations:
    kubernetes.io/service-account.name: konflux-token-writer
type: kubernetes.io/service-account-token
EOF
```

The manually-created `konflux-token-writer-token` Secret yields a **long-lived**
token (no expiry), so this delivery credential does not itself need rotating.

**2. Push kubeconfig on `kflux-rhel-p01`.** Build a kubeconfig that authenticates
as `konflux-token-writer` against this cluster and store it in `ymir-tenant`,
where the CronJob mounts it:

```bash
# Still logged in to the gateway cluster:
SERVER=https://api.prod-scale-spoke1-dc-rdu3.prod-scale-mgmthub1-dc-rdu3.itup.redhat.com:6443
NS=jotnar-ymir--jotnar-ymir
TOKEN=$(oc -n "$NS" get secret konflux-token-writer-token -o jsonpath='{.data.token}' | base64 -d)
CA=$(oc -n "$NS" get secret konflux-token-writer-token -o jsonpath='{.data.ca\.crt}')  # already base64
cat > push-kubeconfig <<EOF
apiVersion: v1
kind: Config
clusters:
  - name: gateway
    cluster:
      server: ${SERVER}
      certificate-authority-data: ${CA}
contexts:
  - name: push
    context: {cluster: gateway, namespace: ${NS}, user: konflux-token-writer}
current-context: push
users:
  - name: konflux-token-writer
    user: {token: ${TOKEN}}
EOF

# Switch to the ymir-tenant context on kflux-rhel-p01, then:
oc --context <ymir-tenant-on-kflux-rhel-p01> -n ymir-tenant \
  create secret generic konflux-token-push-kubeconfig --from-file=kubeconfig=push-kubeconfig

shred -u push-kubeconfig   # remove the local copy
```

Verify the whole chain by triggering one run on `kflux-rhel-p01`:

```bash
oc -n ymir-tenant create job --from=cronjob/konflux-token-rotation rotate-test
oc -n ymir-tenant logs job/rotate-test     # expect "Rotation complete."
# Back on the gateway cluster:
oc -n jotnar-ymir--jotnar-ymir get secret konflux-bot-0-token
```

### Gateway wiring

`deployment-mcp-gateway.yml` mounts `konflux-bot-0-token` as a directory and
sets `KONFLUX_TOKEN_FILE=/home/mcp/konflux/token`, together with
`KONFLUX_API_URL`, `KUBEARCHIVE_API_URL`, and `KONFLUX_PIPELINE_URL`.
The production manifests select Konflux in both `deployment-mcp-gateway.yml`
and `configmap-agents-env.yml`. The gateway uses the setting to register the
Konflux build tools; backport, rebase, and MR-consolidation agents use it to
prepare the pushed commit that Konflux builds. Restart those agent deployments
after changing the ConfigMap so their pods read the new value.

## API Authentication (OIDC)

The API validates OIDC Bearer tokens (JWTs) directly using an aiohttp
middleware (`ymir/api/auth.py`).  Tokens are verified against the OIDC
provider's JWKS endpoint — no login redirects, no sessions, no sidecar.
Clients obtain tokens externally and present them as
`Authorization: Bearer <token>`.

### Architecture

```
  Browser (trace server UI)          CLI (curl / oidc-agent)
         |                                  |
    PKCE login flow                    Bearer token
         |                                  |
         v                                  v
  +----- trace-server ------+    +------ API (:8080) -----+
  |  serves SPA + /oidc-    |    |  validates JWT via     |
  |  config.json            |    |  JWKS (jwcrypto)       |
  +--------------------------+   +-------------------------+
```

### Browser usage (trace server UI)

1. Visit the trace server at `https://ymir.redhat.com` (or `https://trace-server-jotnar-ymir--jotnar-ymir.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com`)
2. Click "login" in the header — redirects to Red Hat SSO
3. After login, navigate to "submit" to submit consolidation jobs
4. The SPA manages tokens automatically (PKCE flow)

### CLI usage

```bash
# Using oidc-agent (one-time setup: oidc-gen ymir-api):
curl -H "Authorization: Bearer $(oidc-token ymir-api)" \
  https://api-jotnar-ymir--jotnar-ymir.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/api/consolidation \
  -H 'Content-Type: application/json' \
  -d '{"package":"expat","target_branch":"rhel-9.8.0"}'
```

### Required secrets and ConfigMaps

| Resource | Type | Purpose |
|---|---|---|
| `api-oidc-env` | ConfigMap | `OIDC_PROVIDER_URL` + CORS origins for the API JWT validation middleware |
| `trace-server-oidc-env` | ConfigMap | `OIDC_AUTHORITY`, `OIDC_CLIENT_ID`, `OIDC_API_URL`, `OIDC_SCOPE` for the trace server SPA |

### OIDC client registration

Manage the Ymir OIDC client through [CIAM Client Enablements self-service](https://gitlab.cee.redhat.com/ciam-s/client-enablements). Its definition is [`clients/jotnar-project/client-api.yaml`](https://gitlab.cee.redhat.com/ciam-s/client-enablements/-/blob/main/clients/jotnar-project/client-api.yaml). Set the grant, PKCE, redirect URIs, and scopes there. After CIAM processes the change, use the client ID from its success notification; a change can create a client with a new ID.

Verify these settings for the registration and deployment:

1. **OIDC Provider URL** — the Keycloak realm URL (e.g. `https://sso.redhat.com/auth/realms/redhat-external`)
2. **Public OIDC Client registration** with:
   - Client type: **public** (no client secret)
   - PKCE required: **yes** (S256)
   - Allowed redirect URIs: `https://ymir.redhat.com/*` and `https://trace-server-jotnar-ymir--jotnar-ymir.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com/*`
   - Allowed web origins: `https://ymir.redhat.com` and `https://trace-server-jotnar-ymir--jotnar-ymir.apps.int.prod-scale-spoke1-dc-rdu3.itup.redhat.com`
   - Standard flow enabled (Authorization Code)
   - Scopes: `id.username` (the `openid` scope is implicit at sso.redhat.com)
3. **Client ID** assigned by the registration. Set `OIDC_CLIENT_ID` in `configmap-trace-server-oidc-env.yml` to this ID; apply the ConfigMap and restart the `otel-collector` deployment so the trace server loads it.
4. **JWKS endpoint URL** — usually `${provider_url}/protocol/openid-connect/certs` (auto-discoverable from `.well-known/openid-configuration`)
5. **Confirmation** that access tokens are JWTs (not opaque) so they can be validated via JWKS without introspection

## Jira Issue Fetcher Deployment

Two CronJobs run the fetcher with different JQL queries:

| CronJob | Schedule | QUERY | ConfigMap |
|---|---|---|---|
| `jira-issue-fetcher` | `*/15 * * * *` | Main CVE batch — submits up to `MAX_ISSUES` eligible requests to Temporal each run | `jira-issue-fetcher-filter-env` |
| `jira-issue-fetcher-todo` | `*/5 * * * *` | `labels = "ymir_todo"` OR `labels = "ymir_todo_triage"` OR consolidation labels (`ymir_consolidate_base`, `ymir_consolidate_next`) | `jira-issue-fetcher-todo-env` |

Both share the common knobs (`MAX_ISSUES`, `LOGLEVEL`, `SKIP_MODULAR`) from `jira-issue-fetcher-env`. `SKIP_MODULAR` controls whether modular issues (Downstream Component matching `module:stream/pkg`) are enqueued for triage (`false`) or silently dropped (`true`; code default). Components excluded from scope are part of the Jira filter itself, maintained (with rationale per component) in the separate [`cve-scope`](https://gitlab.cee.redhat.com/jotnar-project/cve-scope) repo — not in a configmap or env var.

The `jira-issue-fetcher-todo` runs every 5 minutes and processes:
- **User-triggered issues**: Any issue tagged with `ymir_todo` (full pipeline) or `ymir_todo_triage` (stop after triage) by a maintainer (not filtered by component, processes regardless of scope exclusions)
- **Consolidation requests**: Issue pairs tagged with `ymir_consolidate_base` and `ymir_consolidate_next` to trigger MR consolidation (see `configmap-jira-issue-fetcher-todo-env.yml` for the exact JQL)

Both fetchers also process consolidation labels. Each pod mounts the shared
configmap plus its per-cron QUERY configmap. To target a different batch, edit
the corresponding configmap and re-apply.

Both CronJobs ship with `suspend: false` and run on their schedules out of the box. Pause or resume either one:

```bash
make suspend-jira-issue-fetcher          # stop scheduled runs
make unsuspend-jira-issue-fetcher        # resume scheduled runs
make suspend-jira-issue-fetcher-todo     # stop scheduled runs
make unsuspend-jira-issue-fetcher-todo   # resume scheduled runs
```

These patch the live CronJob (`oc patch ... suspend`). Running the deployment
target (`make deploy`) resets each CronJob to the `suspend` value in
its manifest (both default to `false`), so to change the default permanently
edit `suspend` in the manifest.

**Manual on-demand runs** work regardless of the suspend state — `suspend` only stops the scheduler, not manual triggers:

```bash
make run-jira-issue-fetcher       # trigger a one-off run now (works even when suspended)
make run-jira-issue-fetcher-todo  # ymir_todo sweep
```

If a scheduled run is already active, check before triggering manually to avoid pushing duplicate issues to the queue:

```bash
oc get jobs -l app=jira-issue-fetcher
```

## Agent runtime knobs (`agents-env` ConfigMap)

| Key | Default | Effect |
|---|---|---|
| `JIRA_ALLOW_STATUS_CHANGES` | `"false"` | When `"false"`, agents do NOT change Jira issue statuses (no "New" → "In Progress" on rebase/backport start, no "Release Pending" / "Closed" on verification finish) and the preliminary-testing agent does NOT set `Preliminary Testing = Pass` (that field admits the build into a compose, triggers erratum creation, and moves the issue to Integration). Flip to `"true"` to allow all of the above. `DRY_RUN=true` further short-circuits these writes independently. |

To enable production status transitions:

```bash
oc patch configmap agents-env --type merge -p '{"data":{"JIRA_ALLOW_STATUS_CHANGES":"true"}}'
oc rollout restart deployment/triage-controller  # plus any other affected deployments
```

## Cut over triage to Temporal

`make deploy` installs Temporal and its PostgreSQL database in the Ymir
OpenShift namespace. It creates the database credentials on the first deploy,
initializes the SQL schemas, and ensures Temporal's `default` namespace exists.
The controller, execution pods, and Jira producers all connect to
`temporal:7233` through the cluster Service. The controller uses its own
service account to provision execution pods with the existing worker and
gateway images.

`make deploy` creates the project-local `temporal-mtls` Secret on first use.
It requires OpenSSL on the machine running the deploy script. The Secret
contains server and client certificate pairs and a CA certificate. The deploy
script discards the signing key. For a fresh staging install, run this from
the repository root before applying Temporal workloads:

```bash
sh openshift/scripts/create_temporal_tls_secret.sh jotnar-ymir--staging
```

The frontend requires mTLS on port 7233. The network policy allows that
port from the triage controller, execution pods, producers, and operations
jobs. PostgreSQL accepts port 5432 from the Temporal server pod. The worker
mounts the client key separately from the model's local tool container.

When enabling mTLS on an existing installation, pause producers and let
execution pods finish. Roll out Temporal, the controller, and the producer
manifests before resuming submissions.

At deploy time, the helper renews the CA and both certificate pairs when any
certificate has fewer than 30 days left. If triage execution pods are active,
pause producers, let the pods finish, and retry the deploy. Renewal briefly
stops the controller.
The deploy rolls Temporal with the new credentials, verifies mTLS by running
the namespace job, then brings the controller back. Retry an interrupted deploy
to finish rolling out the current certificate revision. Plan a deploy before
the certificates expire.

For manual staging renewal with the helper, restart Temporal and wait for its
rollout before reapplying the controller deployment. Reconnect any external
clients using the renewed CA and client certificate.

Operators can use the Temporal CLI from the controller:

```bash
oc exec deployment/triage-controller -- temporal workflow list
```

For a direct port-forward, configure the approved client certificate, key,
and CA files and set `--tls-server-name temporal` to verify the service's
identity through the local endpoint.

Workflow state stays in the cluster-local `temporal-db-data` claim across
pod restarts. The Temporal namespace retains closed workflow history for
seven days. Jira and GitLab remain the durable records for recovery after
cluster loss.

The Temporal PostgreSQL image is pinned by digest in
`imagestream-temporal.yml`. Update the digest as part of a deliberate
database upgrade and validate the new image against the existing data.

The single triage controller refreshes a heartbeat on its Temporal worker
event loop every five seconds. OpenShift uses that heartbeat for readiness
and liveness. A heartbeat older than 30 seconds fails the probes, and
repeated liveness failures trigger a container restart. The startup probe
allows five minutes for initialization.

A controller startup identity change aborts an in-flight package batch,
including after a full cluster shutdown. Inspect Jira and GitLab for downstream
effects and add `ymir_todo` to start a fresh batch when needed. Temporal history
can be used to inspect the batch; deployments do not run a recovery scan.

1. Publish the updated C10S agent, fetcher, and sweep images.
2. For an existing Redis installation, suspend the old fetcher and sweep
   CronJobs and let outstanding Jobs finish. Stop any other legacy triage
   queue producers. Let the workers finish queued and in-flight requests, then scale
   `deployment/triage-agent` to zero. After shutdown, verify that
   `triage_queue`, `triage_queue_todo`, and `triage_queue_delayed` are empty.
   Shutdown can put an unfinished request back. Check the two lists with
   `LLEN` and the delayed sorted set with `ZCARD` in Valkey. Reconcile Jira
   labels, GitLab MRs, and incomplete legacy rebase sibling groups before deploying.
3. Apply the updated manifests and verify that `deployment/triage-controller`
   is ready. Resume any CronJobs you suspended and verify a Jira discovery request,
   a postponed-issue retry, and a manual submission in Temporal. Retire the
   scaled-down deployment. The downstream fix and reproducer queues remain
   in Valkey.

To roll back, suspend the fetcher and sweep CronJobs and stop other sources
of new triage requests. Reconcile accepted triage and package-stream workflows
and their downstream effects before switching to the previous release.
Restore unfinished work using Jira and GitLab.

### Sustaining triage deployment

Before the first Temporal deployment, include the Sustaining fetchers in the
producer pause above. Drain `triage_queue_sustaining`,
`triage_queue_sustaining_todo`, and `triage_queue_delayed_sustaining`. Scale
`deployment/triage-agent-sustaining` to zero and recheck those queues after
shutdown. The namespace needs the `vertex-key-sustaining` Secret with the
`jotnar-vertex-sustaining.json` key.

Run the normal `make deploy`. It applies the Sustaining fix workers and
Temporal fetchers. Once the shared Temporal controller and Sustaining fix
workers are ready, delete the scaled-down legacy deployment if it exists.

## Triggering the Pipeline Manually

Submit a Jira issue to Temporal using the controller:

```bash
make process ISSUE=RHEL-XXXX
make process ISSUE=RHEL-XXXX FORCE_CVE_TRIAGE=true
make process ISSUE=RHEL-XXXX SUSTAINING=true
make retry-triage ISSUE=RHEL-XXXX SUSTAINING=true
```

### Triggering a reproducer job

When triage auto-enqueue is enabled (`TRIAGE_ENQUEUE_REPRODUCER=true`, the
OpenShift default), eligible triage resolutions LPUSH reproducer jobs
automatically. You can still enqueue manually (same flags as local
`make trigger-reproducer`):

```bash
make trigger-reproducer JIRA_ISSUE=RHEL-12345 PACKAGE=bind

make trigger-reproducer \
  JIRA_ISSUE=RHEL-12345 \
  PACKAGE=bind \
  CVE_ID=CVE-2025-12345 \
  FIX_VERSION=rhel-10.1 \
  TARGET_BRANCH=c10s

make show-reproducer-queue
make logs-reproducer
```

Requires an active `oc login` to the `jotnar-ymir--jotnar-ymir` project.

## Inspecting queues and following logs

Run these from the `openshift/` directory (they shell into the `valkey` pod via `oc exec`, so an active `oc login` to the project is required).

### Queue contents

Each `show-*-queue` target lists the Jira issue keys currently waiting in a queue, oldest-first (next to be popped). Every input queue has a priority twin (`<queue>_todo`) that the agents drain first for `ymir_todo`-triggered tasks, so those targets print the `_todo` queue before the normal one.

```bash
make show-rebase-queue-c9s      # rebase_queue_c9s_todo + rebase_queue_c9s
make show-rebase-queue-c10s     # rebase_queue_c10s_todo + rebase_queue_c10s
make show-backport-queue-c9s    # backport_queue_c9s_todo + backport_queue_c9s
make show-backport-queue-c10s   # backport_queue_c10s_todo + backport_queue_c10s
make show-rebuild-queue-c9s     # rebuild_queue_c9s_todo + rebuild_queue_c9s
make show-rebuild-queue-c10s    # rebuild_queue_c10s_todo + rebuild_queue_c10s
make show-backport-queue-c9s-sustaining  # Sustaining backport queue and its priority twin
make show-reproducer-queue      # reproducer_queue_todo + reproducer_queue
make show-clarification-queue   # clarification_needed_queue (no priority twin)
make show-error-list            # per-issue / per-tool-error breakdown via scripts/error_list.py (open issues only)
make show-error-list INCLUDE_CLOSED=true  # also entries of closed Jira issues
```

### Following pod logs

Each `logs-*` target follows (`oc logs -f`) the corresponding deployment's pod:

```bash
make logs-triage           # triage-controller
make logs-backport-c9s     # backport-agent-c9s
make logs-backport-c10s    # backport-agent-c10s
make logs-rebase-c9s       # rebase-agent-c9s
make logs-rebase-c10s      # rebase-agent-c10s
make logs-rebuild-c9s      # rebuild-agent-c9s
make logs-rebuild-c10s     # rebuild-agent-c10s
make logs-backport-c9s-sustaining  # backport-agent-c9s-sustaining
make logs-reproducer       # reproducer-agent
make logs-mcp              # mcp-gateway
make logs-valkey           # valkey
make logs-phoenix          # phoenix
make logs-redis-commander  # redis-commander
make logs-otel-collector   # otel-collector
```

## Image rebuilds

Images are built and pushed to the `quay.io/jotnar` namespace by the
[Build and push GitHub Actions workflow](../.github/workflows/build-and-push.yml).
The workflow runs automatically when changes are pushed to `main` and can also
be started manually from GitHub Actions. It builds the BeeAI agent images,
MCP gateway, API, trace server, Phoenix, Jira fetcher, MR cleanup, and sweep
images used by the OpenShift manifests.
