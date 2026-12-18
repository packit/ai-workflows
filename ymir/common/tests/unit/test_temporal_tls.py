import pytest

from ymir.common.temporal_tls import TEMPORAL_TLS_PATHS, temporal_tls_config


def test_temporal_tls_is_optional_for_local_development(monkeypatch):
    for name in (*TEMPORAL_TLS_PATHS, "TEMPORAL_TLS_SERVER_NAME"):
        monkeypatch.delenv(name, raising=False)
    assert temporal_tls_config() is False


def test_temporal_client_loads_all_mtls_credentials(monkeypatch, tmp_path):
    for name, contents in zip(TEMPORAL_TLS_PATHS, (b"ca", b"cert", b"key"), strict=True):
        path = tmp_path / name
        path.write_bytes(contents)
        monkeypatch.setenv(name, str(path))
    monkeypatch.setenv("TEMPORAL_TLS_SERVER_NAME", "temporal")
    tls = temporal_tls_config()
    assert tls.server_root_ca_cert == b"ca"
    assert tls.client_cert == b"cert"
    assert tls.client_private_key == b"key"
    assert tls.domain == "temporal"


@pytest.mark.parametrize("value", ["", "/ca.crt"])
def test_partial_temporal_tls_configuration_fails_closed(monkeypatch, value):
    for name in TEMPORAL_TLS_PATHS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(TEMPORAL_TLS_PATHS[0], value)
    with pytest.raises(ValueError, match="Temporal mTLS requires"):
        temporal_tls_config()
