#!/bin/sh

set -e

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
cd "$SCRIPT_DIR"

oc project jotnar-ymir--jotnar-ymir

apply() {
    echo "Applying $1 ..."
    oc apply -n jotnar-ymir--jotnar-ymir -f "$1"
}

apply_temporal_tls_deployment() {
    local manifest
    # Track the current bundle even when resuming an interrupted deploy.
    manifest=$(oc patch --local -f "$1" --type=merge -o yaml \
        -p "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"ymir.redhat.com/temporal-tls-revision\":\"$temporal_tls_revision\"}}}}}") ||
        return 1
    printf '%s\n' "$manifest" | oc apply -n jotnar-ymir--jotnar-ymir -f -
}

wait_for_imported_tags() {
    local image=$1
    local max_retries=30
    local retry=0
    local delay=2

    # A freshly created image stream has no tag status until its first import
    # completes, and an import that is still in progress or has failed keeps
    # the previous image in place. Workload manifests applied in that window
    # keep their short image names unresolved or pin a stale image, so wait
    # until every configured tag resolves to a digest-pinned reference of the
    # requested tag generation.
    local tags
    tags=$(oc get imagestream "$image" -o jsonpath='{.spec.tags[*].name}' 2>/dev/null)
    if [ -z "$tags" ]; then
        echo "Image stream $image defines no tags"
        return 1
    fi

    while [ $retry -lt $max_retries ]; do
        local missing=""
        local reference
        for tag in $tags; do
            reference=$(oc get istag "$image:$tag" \
                -o jsonpath='{.image.dockerImageReference}' \
                2>/dev/null) || reference=""

            case "$reference" in
                *@sha256:*) ;;
                *) missing="$missing $tag"; continue ;;
            esac

            # The tagged image lags the requested tag generation while an
            # import is pending, so a digest alone does not mean the tag is
            # current. A generation read that fails or comes back without
            # the observed generation counts as pending too, while a tag
            # with no requested generation has no import to wait for.
            local generations observed requested
            if ! generations=$(oc get istag "$image:$tag" \
                -o jsonpath='{.generation}/{.tag.generation}' \
                2>/dev/null); then
                missing="$missing $tag"
                continue
            fi
            observed=${generations%%/*}
            requested=${generations#*/}
            if [ -z "$observed" ] || { [ -n "$requested" ] && [ "$observed" != "$requested" ]; }; then
                missing="$missing $tag"
            fi
        done

        if [ -z "$missing" ]; then
            return 0
        fi

        retry=$((retry + 1))
        if [ $retry -lt $max_retries ]; then
            sleep "$delay"
        fi
    done

    echo "Image stream $image has no current digest-pinned reference for tag(s):$missing after $max_retries attempts"
    return 1
}

verify_imported_image() {
    local image=$1
    local missing=""

    # An imported tag can record a digest that the source registry no longer
    # serves (the upstream tag moved or was pruned), and workloads pinned to
    # such a digest fail with ImagePullBackOff, so confirm the registry still
    # serves every resolved reference.
    local tags
    tags=$(oc get imagestream "$image" -o jsonpath='{.spec.tags[*].name}' 2>/dev/null)
    if [ -z "$tags" ]; then
        echo "Image stream $image defines no tags"
        return 1
    fi
    local reference
    for tag in $tags; do
        reference=$(oc get istag "$image:$tag" \
            -o jsonpath='{.image.dockerImageReference}' 2>/dev/null) || reference=""

        if ! oc image info "$reference" >/dev/null 2>&1; then
            missing="$missing $tag"
        fi
    done

    if [ -n "$missing" ]; then
        echo "Image stream $image has no pullable image for tag(s):$missing"
        echo "Note: the source registry is probed with local credentials, log in to it if the image is private"
        return 1
    fi
}

import_image() {
    local image=$1
    local max_retries=5
    local retry=0
    local delay=2

    echo "Importing image $image ..."

    while [ $retry -lt $max_retries ]; do
        if oc import-image "$image" --all &&
            wait_for_imported_tags "$image" &&
            verify_imported_image "$image"; then
            return 0
        fi

        retry=$((retry + 1))
        if [ $retry -lt $max_retries ]; then
            echo "Import failed, retrying in ${delay}s... (attempt $retry/$max_retries)"
            sleep "$delay"
            delay=$((delay * 2))
        fi
    done

    echo "Failed to import image $image after $max_retries attempts"
    return 1
}

verify_image_references() {
    echo "Verifying that all workload images are fully qualified ..."

    # Short image names are resolved by the imagestream lookup only while an
    # object is created or its image field changes; anything still unresolved
    # after the apply wave would fail with ImagePullBackOff forever, so make
    # the deployment fail loudly instead.
    local workloads
    if ! workloads=$(oc get cronjobs,deployments,statefulsets,daemonsets -n jotnar-ymir--jotnar-ymir -o json); then
        echo "Could not list the namespace workloads to verify image references"
        return 1
    fi

    printf '%s' "$workloads" | python3 scripts/verify_images.py
}

patch_route_tls_from_secret() {
    local route=$1
    local secret=$2

    if ! oc get secret "$secret" -o name >/dev/null 2>&1; then
        echo "WARNING: TLS secret '$secret' not found — skipping cert patch for route '$route'"
        return 0
    fi

    echo "Patching route $route with TLS cert/key from secret $secret ..."
    local cert key patch
    cert=$(oc get secret "$secret" -o jsonpath='{.data.tls\.crt}' | base64 -d)
    key=$(oc get secret "$secret" -o jsonpath='{.data.tls\.key}' | base64 -d)

    # Construct the payload separately so shell quoting is unambiguous and a
    # Python failure stops deployment before oc receives an empty patch.
    patch=$(python3 -c '
import json, sys
print(json.dumps({"spec":{"tls":{
    "certificate": sys.argv[1],
    "key": sys.argv[2],
}}}))
' "$cert" "$key") || return 1
    oc patch route "$route" --type merge -p "$patch"
}

# Egress rules
apply tenant-egress.yml

# Service-CA bundle (must be applied before TLS-consuming deployments)
apply configmap-service-ca.yml

# Shared ConfigMaps
apply configmap-agents-env.yml
apply configmap-chat-env.yml
apply configmap-agents-env-sustaining.yml
apply configmap-chat-env-sustaining.yml
apply configmap-endpoints-env.yml
apply configmap-jira-env.yml
apply configmap-kerberos-env.yml
apply configmap-temporal-triage-env.yml

# Temporal and its cluster-local database
apply imagestream-temporal.yml
import_image temporal
temporal_db_secret=$(oc get secret temporal-db --ignore-not-found -o name)
if [ -z "$temporal_db_secret" ]; then
    temporal_db_password=$(python3 -c 'import secrets; print(secrets.token_hex(24))')
    printf '%s' "$temporal_db_password" | oc create secret generic temporal-db --from-file=password=/dev/stdin
    unset temporal_db_password
fi
apply networkpolicy-temporal.yml
apply networkpolicy-temporal-db.yml
apply configmap-temporal-db-init.yml
apply pvc-temporal-db-data.yml
apply service-temporal-db.yml
apply deployment-temporal-db.yml
apply configmap-temporal-dynamic-config.yml
apply service-temporal.yml
temporal_tls_revision=$(sh scripts/create_temporal_tls_secret.sh jotnar-ymir--jotnar-ymir)
apply_temporal_tls_deployment deployment-temporal.yml
oc rollout status deployment/temporal --timeout=5m
temporal_namespace_job=$(oc create -f job-temporal-namespace.yml -o name)
oc wait --for=condition=complete "$temporal_namespace_job" --timeout=3m

# Phoenix PostgreSQL database
apply imagestream-phoenix-db.yml
import_image phoenix-db
apply pvc-phoenix-db-data.yml
apply service-phoenix-db.yml
apply deployment-phoenix-db.yml

# Phoenix (observability)
apply imagestream-phoenix.yml
import_image phoenix
apply pvc-phoenix-data.yml
apply service-phoenix.yml
apply route-phoenix.yml
apply deployment-phoenix.yml

# OTel Collector + Trace Server
apply imagestream-trace-server.yml
import_image trace-server
apply configmap-otel-collector-config.yml
apply configmap-trace-server-oidc-env.yml
apply pvc-trace-server-data.yml
apply service-otel-collector.yml
apply route-trace-server.yml
apply route-trace-server-cname.yml
patch_route_tls_from_secret trace-server-cname ymir-cname-tls
apply deployment-otel-collector.yml

# Valkey
apply imagestream-valkey.yml
import_image valkey
apply pvc-valkey-data.yml
apply service-valkey.yml
apply deployment-valkey.yml

# Redis Commander
apply imagestream-redis-commander.yml
import_image redis-commander
apply service-redis-commander.yml
apply route-redis-commander.yml
apply deployment-redis-commander.yml

# MCP Server
apply imagestream-mcp-gateway.yml
import_image mcp-server
apply pvc-mcp-server-git-repos.yml
apply service-mcp-gateway.yml
apply deployment-mcp-gateway.yml

# API
apply imagestream-api.yml
import_image ymir-api
apply configmap-api-oidc-env.yml
apply service-api.yml
apply route-api.yml
apply deployment-api.yml

# BeeAI Agents
apply imagestream-beeai-agent.yml
import_image beeai-agent
apply serviceaccount-triage-controller.yml
apply role-triage-controller.yml
apply rolebinding-triage-controller.yml
apply_temporal_tls_deployment deployment-triage-controller.yml
apply deployment-backport-agent-c9s.yml
apply deployment-backport-agent-c10s.yml
apply deployment-rebase-agent-c9s.yml
apply deployment-rebase-agent-c10s.yml
apply deployment-rebuild-agent-c9s.yml
apply deployment-rebuild-agent-c10s.yml
apply deployment-reproducer-agent.yml
apply deployment-mr-consolidation-agent-c9s.yml
apply deployment-mr-consolidation-agent-c10s.yml
apply deployment-backport-agent-c9s-sustaining.yml
apply deployment-backport-agent-c10s-sustaining.yml
apply deployment-rebase-agent-c9s-sustaining.yml
apply deployment-rebase-agent-c10s-sustaining.yml
apply deployment-rebuild-agent-c9s-sustaining.yml
apply deployment-rebuild-agent-c10s-sustaining.yml
apply deployment-mr-consolidation-agent-c9s-sustaining.yml
apply deployment-mr-consolidation-agent-c10s-sustaining.yml

# Recover orphaned package coordination once the controller is polling.
oc rollout status deployment/triage-controller --timeout=5m
triage_recovery_job=$(oc create -f job-triage-coordination-recovery.yml -o name)
if ! oc wait --for=condition=complete "$triage_recovery_job" --timeout=11m; then
    oc logs "$triage_recovery_job" || true
    exit 1
fi
oc logs "$triage_recovery_job" || true

# Jira Issue Fetcher
apply imagestream-jira-issue-fetcher.yml
import_image jira-issue-fetcher
apply configmap-jira-issue-fetcher-env.yml
apply configmap-jira-issue-fetcher-filter-env.yml
apply configmap-jira-issue-fetcher-todo-env.yml
apply configmap-jira-issue-fetcher-filter-env-sustaining.yml
apply configmap-jira-issue-fetcher-todo-env-sustaining.yml
apply cronjob-jira-issue-fetcher.yml
apply cronjob-jira-issue-fetcher-todo.yml
apply cronjob-jira-issue-fetcher-sustaining.yml
apply cronjob-jira-issue-fetcher-todo-sustaining.yml

# MR Cleanup
apply imagestream-mr-cleanup.yml
import_image mr-cleanup
apply cronjob-mr-cleanup.yml

# Postponed Issue Sweeps
apply imagestream-sweep.yml
import_image sweep
apply cronjob-sweep-dependency.yml
apply cronjob-sweep-y-stream.yml
apply cronjob-sweep-pr-pending.yml
apply cronjob-sweep-no-patch.yml

# Fail the deployment when any workload kept an unresolved short image name
verify_image_references
