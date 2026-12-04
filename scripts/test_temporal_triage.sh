#!/usr/bin/env bash
set -euo pipefail

engine=$1
test_image=$2
scratch=$(mktemp -d)
network="ymir-temporal-test-${scratch##*.}"
temporal_container="$network-temporal"
valkey_container="$network-valkey"
test_container="$network-runner"

cleanup() {
    "$engine" rm -f "$test_container" "$temporal_container" "$valkey_container" >/dev/null 2>&1 || true
    "$engine" network rm "$network" >/dev/null 2>&1 || true
    rmdir "$scratch"
}
trap cleanup EXIT

"$engine" network create --internal "$network" >/dev/null
"$engine" run --detach --name "$temporal_container" --network "$network" --network-alias temporal \
    --entrypoint temporal docker.io/temporalio/admin-tools:1.32.2 \
    server start-dev --ip 0.0.0.0 --headless >/dev/null
"$engine" run --detach --name "$valkey_container" --network "$network" --network-alias valkey \
    docker.io/valkey/valkey:8 >/dev/null

for ((attempt = 1; attempt <= 30; attempt++)); do
    if "$engine" exec "$temporal_container" temporal operator cluster health >/dev/null 2>&1 &&
        "$engine" exec "$valkey_container" valkey-cli ping | grep -qx PONG; then
        "$engine" run --rm --name "$test_container" --network "$network" \
            --volume "$PWD:/src:z" \
            --env TEMPORAL_TEST_ADDRESS=temporal:7233 \
            --env TEMPORAL_TEST_REDIS_URL=redis://valkey:6379/0 \
            "$test_image" make -f Makefile.tests check-temporal-triage
        exit
    fi
    sleep 1
done

echo "Temporal or Valkey did not become ready for the triage tests" >&2
"$engine" logs "$temporal_container" >&2
"$engine" logs "$valkey_container" >&2
exit 1
