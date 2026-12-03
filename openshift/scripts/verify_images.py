#!/usr/bin/env python3
"""Verify that workload pod templates use fully-qualified image references.

The OpenShift manifests reference images through local imagestream names
(``mr-cleanup:prod``). The cluster resolves such short names to digest-pinned
references only while an object is created or its image field changes during
an update; a short name stored in the object spec is never resolved again and
pods created from it fail with ImagePullBackOff because CRI-O falls back to
``docker.io/library/<name>``.

This module is the deployment safety net: ``deploy-oc.sh`` pipes
``oc get cronjobs,deployments -o json`` into it after applying all manifests
and the deployment fails when any container image still lacks a registry
hostname.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable
from typing import Any, TextIO

UNRESOLVED_HINT = """\
Short image names are resolved through the imagestream lookup only when the
object is created or its image field changes. Wait for the imagestream import
to finish and re-create the object, or patch the image to a digest-pinned
reference (for example quay.io/jotnar/<name>@sha256:...)."""


class ImageCheckError(RuntimeError):
    """Raised when the workload list cannot be parsed."""


def image_is_resolved(image: str) -> bool:
    """Return True when *image* carries a registry hostname.

    Mirrors the image reference grammar: when the reference contains a slash,
    its first component is the registry when it looks like a host (contains a
    dot or a port, is ``localhost``, or contains uppercase letters, which are
    not valid in repository names). Anything else — including references
    without a slash such as ``mr-cleanup:prod`` — relies on short-name
    resolution and must not be stored in a workload spec.
    """

    if "/" not in image:
        return False
    first_component = image.split("/", 1)[0]
    return (
        "." in first_component
        or ":" in first_component
        or first_component == "localhost"
        or first_component != first_component.lower()
    )


def pod_template(workload: dict[str, Any]) -> dict[str, Any] | None:
    """Return the pod template of a workload object, if it has one."""

    if not isinstance(workload, dict):
        return None
    spec = workload.get("spec")
    if not isinstance(spec, dict):
        return None
    if "jobTemplate" in spec:
        # CronJob
        job_spec = spec.get("jobTemplate")
        if not isinstance(job_spec, dict):
            return None
        job_spec = job_spec.get("spec")
        if not isinstance(job_spec, dict):
            return None
        template = job_spec.get("template")
        return template if isinstance(template, dict) else None
    # Deployment, DaemonSet, StatefulSet, ReplicaSet, Job, ...
    template = spec.get("template")
    return template if isinstance(template, dict) else None


def find_unresolved_images(
    workloads: Iterable[dict[str, Any]],
) -> list[tuple[str, str, str, str]]:
    """Collect ``(kind, name, container, image)`` for every short image name."""

    findings: list[tuple[str, str, str, str]] = []
    for workload in workloads:
        template = pod_template(workload)
        if not template:
            continue
        pod_spec = template.get("spec")
        if not isinstance(pod_spec, dict):
            continue
        kind = workload.get("kind", "?")
        metadata = workload.get("metadata")
        name = metadata.get("name", "?") if isinstance(metadata, dict) else "?"
        containers = list(pod_spec.get("initContainers") or []) + list(pod_spec.get("containers") or [])
        for container in containers:
            if not isinstance(container, dict):
                continue
            image = container.get("image")
            if isinstance(image, str) and image and not image_is_resolved(image):
                findings.append((kind, name, container.get("name", "?"), image))
    return findings


def format_findings(findings: list[tuple[str, str, str, str]]) -> str:
    lines = [
        f"ERROR: unresolved image in {kind}/{name} container '{container}': {image}"
        for kind, name, container, image in findings
    ]
    lines.append(UNRESOLVED_HINT)
    return "\n".join(lines)


def run(stream: TextIO) -> int:
    """Check the Kubernetes list read from *stream*; return a shell exit code."""

    try:
        payload = json.load(stream)
    except ValueError as error:
        raise ImageCheckError(f"could not parse the workload list: {error}") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ImageCheckError("expected a Kubernetes list object with an 'items' array")

    findings = find_unresolved_images(payload["items"])
    if findings:
        print(format_findings(findings), file=sys.stderr)
        return 1
    return 0


def main() -> int:
    try:
        return run(sys.stdin)
    except ImageCheckError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
