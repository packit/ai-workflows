#!/bin/sh
set -eu

namespace=${1:?Usage: create_temporal_tls_secret.sh OPENSHIFT_NAMESPACE}
existing=$(oc -n "$namespace" get secret temporal-mtls --ignore-not-found -o name)
if [ -n "$existing" ]; then
    exit 0
fi

umask 077
tls_dir=$(mktemp -d)
trap 'rm -rf "$tls_dir"' EXIT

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

oc -n "$namespace" create secret generic temporal-mtls \
    --from-file="ca.crt=$tls_dir/ca.crt" \
    --from-file="server.crt=$tls_dir/server.crt" \
    --from-file="server.key=$tls_dir/server.key" \
    --from-file="client.crt=$tls_dir/client.crt" \
    --from-file="client.key=$tls_dir/client.key"
