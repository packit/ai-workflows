#!/bin/sh
set -eu

namespace=${1:?Usage: create_temporal_tls_secret.sh OPENSHIFT_NAMESPACE}
umask 077
tls_dir=$(mktemp -d)
paused_replicas=
trap 'cleanup' EXIT

ocn() {
    oc -n "$namespace" "$@"
}

cleanup() {
    rm -rf "$tls_dir"
    if [ -n "$paused_replicas" ]; then
        ocn scale deployment/triage-controller --replicas="$paused_replicas" >&2
    fi
}

tls_revision() {
    cat "$tls_dir/ca.crt" "$tls_dir/server.crt" "$tls_dir/client.crt" >"$tls_dir/bundle.pem"
    digest=$(openssl dgst -sha256 -r "$tls_dir/bundle.pem")
    printf '%s\n' "${digest%% *}"
}

check_execution_pods() {
    active=$(ocn get pods -l app=ymir-temporal-triage \
        --field-selector='status.phase!=Succeeded,status.phase!=Failed' -o name)
    if [ -n "$active" ]; then
        echo "Temporal TLS renewal requires active triage pods to finish. Retry the deploy after they drain." >&2
        return 1
    fi
}

existing=$(ocn get secret temporal-mtls --ignore-not-found -o name)
if [ -n "$existing" ]; then
    renew=false
    for cert in ca server client; do
        encoded=$(ocn get secret temporal-mtls -o "jsonpath={.data.$cert\\.crt}")
        if ! printf '%s' "$encoded" | base64 -d >"$tls_dir/$cert.crt" ||
            ! openssl x509 -in "$tls_dir/$cert.crt" -noout >/dev/null 2>&1; then
            echo "temporal-mtls contains a missing or invalid $cert.crt in $namespace." >&2
            exit 1
        fi
        if ! openssl x509 -in "$tls_dir/$cert.crt" -checkend 2592000 -noout >/dev/null; then
            renew=true
        fi
    done
    if [ "$renew" = false ]; then
        tls_revision
        exit 0
    fi
    check_execution_pods
fi

openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 730 \
    -subj "/CN=Ymir Temporal CA" -addext 'basicConstraints=critical,CA:TRUE,pathlen:0' \
    -addext 'keyUsage=critical,keyCertSign,cRLSign' \
    -keyout "$tls_dir/ca.key" -out "$tls_dir/ca.crt"

cat >"$tls_dir/server.ext" <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature,keyEncipherment
extendedKeyUsage=serverAuth,clientAuth
subjectAltName=DNS:temporal,DNS:temporal.$namespace.svc,DNS:temporal.$namespace.svc.cluster.local,IP:127.0.0.1
EOF
cat >"$tls_dir/client.ext" <<'EOF'
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=clientAuth
EOF

for role in server client; do
    openssl req -new -newkey rsa:3072 -nodes -sha256 -subj "/CN=ymir-temporal-$role" \
        -keyout "$tls_dir/$role.key" -out "$tls_dir/$role.csr"
    openssl x509 -req -sha256 -days 365 -CAcreateserial \
        -CA "$tls_dir/ca.crt" -CAkey "$tls_dir/ca.key" \
        -in "$tls_dir/$role.csr" -extfile "$tls_dir/$role.ext" -out "$tls_dir/$role.crt"
done

if [ -n "$existing" ]; then
    replicas=$(ocn get deployment triage-controller --ignore-not-found -o 'jsonpath={.spec.replicas}')
    if [ "${replicas:-0}" -gt 0 ]; then
        ocn scale deployment/triage-controller --current-replicas="$replicas" --replicas=0 >&2
        paused_replicas=$replicas
    fi
    controller_pods=$(ocn get pods -l app=triage-controller -o name)
    if [ -n "$controller_pods" ]; then
        ocn wait --for=delete pods -l app=triage-controller --timeout=2m >&2
    fi
    # A worker may have been admitted between the first check and scale-down.
    check_execution_pods
    # A failed write may have reached the API server. Leave the controller
    # stopped until deploy reconciles the server revision, including on retry.
    paused_replicas=
    set -- set data secret/temporal-mtls
    echo "Renewing Temporal mTLS certificates in $namespace." >&2
else
    set -- create secret generic temporal-mtls
fi

ocn "$@" \
    --from-file="ca.crt=$tls_dir/ca.crt" \
    --from-file="server.crt=$tls_dir/server.crt" \
    --from-file="server.key=$tls_dir/server.key" \
    --from-file="client.crt=$tls_dir/client.crt" \
    --from-file="client.key=$tls_dir/client.key" >&2
tls_revision
