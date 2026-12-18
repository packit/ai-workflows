"""Load Temporal mTLS credentials supplied to a client container."""

import os
from pathlib import Path

from temporalio.client import TLSConfig

TEMPORAL_TLS_PATHS = (
    "TEMPORAL_TLS_SERVER_CA_CERT_PATH",
    "TEMPORAL_TLS_CLIENT_CERT_PATH",
    "TEMPORAL_TLS_CLIENT_KEY_PATH",
)


def temporal_tls_config() -> TLSConfig | bool:
    paths = [os.getenv(key) for key in TEMPORAL_TLS_PATHS]
    domain = os.getenv("TEMPORAL_TLS_SERVER_NAME")
    if all(path is None for path in paths) and domain is None:
        return False
    if not all(paths):
        raise ValueError("Temporal mTLS requires all three TLS certificate and key paths")
    ca, cert, key = (Path(os.environ[name]).read_bytes() for name in TEMPORAL_TLS_PATHS)
    return TLSConfig(server_root_ca_cert=ca, client_cert=cert, client_private_key=key, domain=domain)
