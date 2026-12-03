import io
import json

import pytest

from openshift.scripts import verify_images


def cronjob(name, image, container="worker", init_image=None):
    template = {
        "metadata": {"labels": {"app": name}},
        "spec": {
            "restartPolicy": "Never",
            "containers": [{"name": container, "image": image}],
        },
    }
    if init_image is not None:
        template["spec"]["initContainers"] = [{"name": "init", "image": init_image}]
    return {
        "apiVersion": "batch/v1",
        "kind": "CronJob",
        "metadata": {"name": name, "namespace": "test"},
        "spec": {"schedule": "0 4 * * *", "jobTemplate": {"spec": {"template": template}}},
    }


def deployment(name, image, container="worker"):
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {"name": name, "namespace": "test"},
        "spec": {
            "template": {
                "metadata": {"labels": {"app": name}},
                "spec": {"containers": [{"name": container, "image": image}]},
            }
        },
    }


@pytest.mark.parametrize(
    "image",
    [
        "quay.io/jotnar/sweep@sha256:9147cd13014f68d0a7e1100552f147b7a5ad4034a0370d614eaa78a995b5ec8e",
        "quay.io/jotnar/beeai-agent:c10s",
        "docker.io/otel/opentelemetry-collector-contrib",
        "docker.io/library/nginx:latest",
        "localhost:5000/my-image:dev",
        "registry.example.com/team/app@sha256:abcdef",
    ],
)
def test_image_with_registry_hostname_is_resolved(image):
    assert verify_images.image_is_resolved(image)


@pytest.mark.parametrize(
    "image",
    [
        "mr-cleanup:prod",
        "beeai-agent:c9s",
        "sweep:prod",
        "library/nginx:latest",
        "my-image",
    ],
)
def test_image_without_registry_hostname_is_unresolved(image):
    assert not verify_images.image_is_resolved(image)


def test_no_findings_when_all_images_are_resolved():
    workloads = [
        cronjob("sweep-dependency", "quay.io/jotnar/sweep@sha256:9147cd13"),
        deployment("triage-agent", "quay.io/jotnar/beeai-c10s@sha256:dfffb375"),
        deployment("otel-collector", "docker.io/otel/opentelemetry-collector-contrib"),
    ]

    assert verify_images.find_unresolved_images(workloads) == []


def test_findings_report_cronjob_with_short_name():
    workloads = [
        cronjob("mr-cleanup", "mr-cleanup:prod", container="mr-cleanup"),
    ]

    findings = verify_images.find_unresolved_images(workloads)

    assert findings == [("CronJob", "mr-cleanup", "mr-cleanup", "mr-cleanup:prod")]


def test_findings_include_init_containers_and_all_workloads():
    workloads = [
        deployment("agent", "quay.io/jotnar/beeai-c10s@sha256:dfffb375"),
        cronjob("broken", "quay.io/jotnar/sweep@sha256:9147", init_image="init-helper:prod"),
        deployment("broken-deploy", "beeai-agent:c9s"),
    ]

    findings = verify_images.find_unresolved_images(workloads)

    assert findings == [
        ("CronJob", "broken", "init", "init-helper:prod"),
        ("Deployment", "broken-deploy", "worker", "beeai-agent:c9s"),
    ]


def test_objects_without_pod_template_are_ignored():
    workloads = [
        {"kind": "ConfigMap", "metadata": {"name": "agents-env"}, "data": {}},
        {"kind": "Deployment", "metadata": {"name": "half-applied"}, "spec": {}},
    ]

    assert verify_images.find_unresolved_images(workloads) == []


def test_run_reports_unresolved_images_and_fails(capsys):
    payload = {
        "kind": "List",
        "items": [
            cronjob("sweep-dependency", "quay.io/jotnar/sweep@sha256:9147cd13"),
            cronjob("mr-cleanup", "mr-cleanup:prod", container="mr-cleanup"),
        ],
    }
    stream = io.StringIO(json.dumps(payload))

    exit_code = verify_images.run(stream)

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "CronJob/mr-cleanup" in captured.err
    assert "mr-cleanup:prod" in captured.err


def test_run_passes_silently_when_everything_is_resolved(capsys):
    payload = {
        "kind": "List",
        "items": [deployment("api", "quay.io/jotnar/ymir-api@sha256:3dd51bd8")],
    }
    stream = io.StringIO(json.dumps(payload))

    exit_code = verify_images.run(stream)

    assert exit_code == 0
    assert capsys.readouterr().out == ""


def test_run_rejects_malformed_input():
    with pytest.raises(verify_images.ImageCheckError):
        verify_images.run(io.StringIO("not json"))


def test_main_reads_stdin(monkeypatch, capsys):
    payload = {"kind": "List", "items": [cronjob("mr-cleanup", "mr-cleanup:prod")]}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    exit_code = verify_images.main()

    assert exit_code == 1
    assert "mr-cleanup:prod" in capsys.readouterr().err


def test_uppercase_first_component_is_treated_as_registry():
    assert verify_images.image_is_resolved("Foo/bar:latest")


def test_main_returns_error_code_on_malformed_input(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("not json"))

    exit_code = verify_images.main()

    assert exit_code == 2
    assert "could not parse" in capsys.readouterr().err


@pytest.mark.parametrize("payload", ["", "   ", '{"kind": "List"}', "[]"])
def test_run_rejects_unusable_input(payload):
    with pytest.raises(verify_images.ImageCheckError):
        verify_images.run(io.StringIO(payload))


def test_cronjob_without_template_is_ignored():
    workload = {
        "kind": "CronJob",
        "metadata": {"name": "half-created"},
        "spec": {"schedule": "0 4 * * *", "jobTemplate": {}},
    }

    assert verify_images.find_unresolved_images([workload]) == []


def test_malformed_entries_are_skipped_rather_than_crashing():
    workloads = [
        "just a string",
        {"kind": "Deployment", "metadata": {"name": "weird-spec"}, "spec": 42},
        cronjob("mr-cleanup", "mr-cleanup:prod"),
    ]

    findings = verify_images.find_unresolved_images(workloads)

    assert findings == [("CronJob", "mr-cleanup", "worker", "mr-cleanup:prod")]
