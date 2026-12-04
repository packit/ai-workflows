from pathlib import Path

import yaml

OPENSHIFT = Path(__file__).resolve().parents[3]


def load_manifest(name):
    return yaml.safe_load((OPENSHIFT / name).read_text())


def temporal_keys(spec):
    volume = next(item for item in spec["volumes"] if item["name"] == "temporal-tls")
    assert volume["secret"]["secretName"] == "temporal-mtls"  # pragma: allowlist secret
    return {item["key"] for item in volume["secret"]["items"]}


def test_temporal_network_and_client_scopes_match():
    frontend = load_manifest("networkpolicy-temporal.yml")
    database = load_manifest("networkpolicy-temporal-db.yml")
    assert frontend["spec"]["podSelector"] == {"matchLabels": {"app": "temporal"}}
    [rule] = frontend["spec"]["ingress"]
    assert rule["ports"] == [{"protocol": "TCP", "port": 7233}]
    [peer] = rule["from"]
    [selector] = peer["podSelector"]["matchExpressions"]
    assert selector["key"] == "app" and selector["operator"] == "In"
    allowed_clients = set(selector["values"])
    clients = {"ymir-temporal-triage"}
    for path in (
        *sorted(OPENSHIFT.glob("cronjob-sweep-*.yml")),
        *sorted(OPENSHIFT.glob("cronjob-jira-issue-fetcher*.yml")),
        OPENSHIFT / "job-temporal-namespace.yml",
        OPENSHIFT / "job-triage-coordination-recovery.yml",
        OPENSHIFT / "deployment-triage-controller.yml",
    ):
        manifest = yaml.safe_load(path.read_text())
        spec = manifest["spec"]
        if manifest["kind"] == "CronJob":
            spec = spec["jobTemplate"]["spec"]
        template = spec["template"]
        app = template["metadata"]["labels"]["app"]
        clients.add(app)
        assert temporal_keys(template["spec"]) == {"ca.crt", "client.crt", "client.key"}
        [container] = template["spec"]["containers"]
        if app.startswith("jira-issue-fetcher"):
            assert container["image"] == "jira-issue-fetcher:prod"
            assert {"configMapRef": {"name": "temporal-triage-env"}} in container["envFrom"]
        assert {"name": "temporal-tls", "mountPath": "/etc/temporal-tls", "readOnly": True} in (
            container["volumeMounts"]
        )
    assert allowed_clients == clients
    assert database["spec"]["podSelector"] == {"matchLabels": {"app": "temporal-db"}}
    assert database["spec"]["ingress"] == [
        {
            "from": [{"podSelector": {"matchLabels": {"app": "temporal"}}}],
            "ports": [{"protocol": "TCP", "port": 5432}],
        }
    ]


def test_temporal_worker_mounts_client_key_away_from_model_tools():
    pod = load_manifest("templates/temporal-worker-pod.yml")["spec"]
    assert not pod.get("shareProcessNamespace")
    assert pod["automountServiceAccountToken"] is False
    assert temporal_keys(pod) == {"ca.crt", "client.crt", "client.key"}
    assert [
        container["name"]
        for container in pod["containers"]
        if any(mount["name"] == "temporal-tls" for mount in container.get("volumeMounts", []))
    ] == ["worker"]


def test_temporal_server_requires_mtls_and_mounts_only_server_credentials():
    spec = load_manifest("deployment-temporal.yml")["spec"]["template"]["spec"]
    [server] = spec["containers"]
    env = {item["name"]: item.get("value") for item in server["env"]}
    assert "TEMPORAL_ALLOW_NO_AUTH" not in env
    assert env["TEMPORAL_TLS_REQUIRE_CLIENT_AUTH"] == "true"
    assert temporal_keys(spec) == {"ca.crt", "server.crt", "server.key"}


def test_shared_controller_capacity_and_sustaining_worker_replicas():
    env = load_manifest("configmap-temporal-triage-env.yml")["data"]
    assert env["YMIR_TRIAGE_MAX_ACTIVE_PODS"] == "6"
    assert not (OPENSHIFT / "deployment-triage-agent-sustaining.yml").exists()
    for workload in OPENSHIFT.glob("deployment-*-agent-*-sustaining.yml"):
        assert load_manifest(workload.name)["spec"]["replicas"] == 1
