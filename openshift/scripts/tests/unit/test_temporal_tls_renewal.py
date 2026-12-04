import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "create_temporal_tls_secret.sh"

FAKE_OC = """\
import base64
import os
import shutil
import sys
from pathlib import Path

state = Path(os.environ["OC_TEST_STATE"])
args = sys.argv[3:]
with (state / "calls").open("a") as log:
    log.write(" ".join(args[:3]) + "\\n")

if args[:3] == ["get", "secret", "temporal-mtls"]:
    if args[-1] == "name":
        if (state / "ca.crt").exists():
            print("secret/temporal-mtls")
    else:
        field = args[-1].removeprefix("jsonpath={.data.").removesuffix("}").replace("\\\\.", ".")
        print(base64.b64encode((state / field).read_bytes()).decode())
elif args[:3] == ["get", "deployment", "triage-controller"]:
    print((state / "replicas").read_text())
elif args[:2] == ["get", "pods"]:
    if "app=ymir-temporal-triage" in args:
        if os.environ["OC_TEST_ACTIVE"] == "active" or (
            os.environ["OC_TEST_ACTIVE"] == "race" and (state / "replicas").read_text() == "0"
        ):
            print("pod/active-triage")
    elif (state / "replicas").read_text() == "0":
        print("pod/triage-controller")
elif args[:2] == ["scale", "deployment/triage-controller"]:
    (state / "replicas").write_text(args[-1].split("=")[1])
elif args[:2] == ["wait", "--for=delete"]:
    pass
elif args[:3] in (["create", "secret", "generic"], ["set", "data", "secret/temporal-mtls"]):
    for option in args:
        if option.startswith("--from-file="):
            key, path = option.removeprefix("--from-file=").split("=", 1)
            shutil.copyfile(path, state / key)
    print("secret/temporal-mtls updated")
else:
    sys.exit("Unexpected oc operation: " + repr(args))
"""


@pytest.fixture
def oc_state(tmp_path):
    if not shutil.which("openssl"):
        pytest.skip("OpenSSL is required to exercise certificate renewal")
    state = tmp_path / "state"
    state.mkdir()
    (state / "replicas").write_text("1")
    oc = tmp_path / "oc"
    oc.write_text(f"#!{sys.executable}\n" + FAKE_OC)
    oc.chmod(0o755)
    return state


def run_helper(state, active=""):
    return subprocess.run(
        ["sh", str(SCRIPT), "testing"],
        env={
            **os.environ,
            "PATH": f"{state.parent}{os.pathsep}{os.environ['PATH']}",
            "OC_TEST_STATE": str(state),
            "OC_TEST_ACTIVE": active,
        },
        capture_output=True,
        text=True,
        check=False,
    )


def shorten_certificate(state, certificate):
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            "/CN=Expiring fixture",
            "-keyout",
            str(state / "fixture.key"),
            "-out",
            str(state / certificate),
        ],
        capture_output=True,
        check=True,
    )


def test_create_only_once_for_valid_certificates(oc_state):
    created = run_helper(oc_state)
    assert created.returncode == 0, created.stderr
    assert len(created.stdout.strip()) == 64
    unchanged = run_helper(oc_state)
    assert unchanged.returncode == 0, unchanged.stderr
    assert unchanged.stdout == created.stdout
    calls = (oc_state / "calls").read_text()
    assert calls.count("create secret generic") == 1
    assert "set data" not in calls and "scale" not in calls


@pytest.mark.parametrize("certificate", ["ca.crt", "server.crt", "client.crt"])
def test_renews_full_bundle_when_a_certificate_is_near_expiry(oc_state, certificate):
    created = run_helper(oc_state)
    assert created.returncode == 0, created.stderr
    shorten_certificate(oc_state, certificate)
    renewed = run_helper(oc_state)
    assert renewed.returncode == 0, renewed.stderr
    assert renewed.stdout != created.stdout
    assert (oc_state / "replicas").read_text() == "0"
    calls = (oc_state / "calls").read_text()
    assert calls.index("scale deployment/triage-controller") < calls.index("set data secret/temporal-mtls")
    subprocess.run(
        [
            "openssl",
            "verify",
            "-CAfile",
            str(oc_state / "ca.crt"),
            str(oc_state / "server.crt"),
            str(oc_state / "client.crt"),
        ],
        capture_output=True,
        check=True,
    )
    retried = run_helper(oc_state)
    assert retried.returncode == 0, retried.stderr
    assert retried.stdout == renewed.stdout
    assert (oc_state / "calls").read_text().count("set data secret/temporal-mtls") == 1


@pytest.mark.parametrize("active", ["active", "race"])
def test_active_execution_prevents_rotation_and_controller_stays_running(oc_state, active):
    created = run_helper(oc_state)
    assert created.returncode == 0, created.stderr
    shorten_certificate(oc_state, "client.crt")
    current_ca = (oc_state / "ca.crt").read_bytes()
    blocked = run_helper(oc_state, active=active)
    assert blocked.returncode != 0
    assert "active triage pods" in blocked.stderr
    assert (oc_state / "ca.crt").read_bytes() == current_ca
    assert (oc_state / "replicas").read_text() == "1"
    assert "set data" not in (oc_state / "calls").read_text()
