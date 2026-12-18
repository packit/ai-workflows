"""Unit tests for the image import functions of openshift/deploy-oc.sh.

Running the script applies the whole namespace, so the function definitions
are extracted from it and executed by ``sh`` with a fake ``oc`` and a no-op
``sleep`` on PATH. The fake ``oc`` is driven by plain files in a state
directory which also record how often each subcommand ran.
"""

import os
import subprocess
from pathlib import Path

DEPLOY_OC = Path(__file__).resolve().parents[3] / "deploy-oc.sh"

DIGEST_REF = (
    "quay.io/jotnar/mr-cleanup@sha256:e451a9995603e4db4391dc6fcac8b9143e89f2d9c5f24e0687fcc06454cb96ec"
)

OC_SCRIPT = """\
#!/bin/sh
# Test double for oc, driven by plain files in $OC_STATE_DIR:
#   tags                      space-separated tag names of the image stream
#   is.fails_from             `oc get imagestream` fails from the Nth call on
#   is.calls                  how often the image stream was read (written)
#   istag.<tag>.ref           reference reported by `oc get istag`
#   istag.<tag>.avail_at      reference appears only after this many reads
#   istag.<tag>.calls         how often the tag was read (written by the fake)
#   istag.<tag>.generations   observed/requested tag generation pair, pending
#                             while an import has not completed
#   istag.<tag>.gens_pending  the pending pair is reported for this many
#                             reads, then the generations match
#   istag.<tag>.gens_refuse   the generation read fails while the file exists
#   pullable                  references accepted by `oc image info`
#   import.fails_first        `oc import-image` fails for the first N calls
#   import.calls              how often an import was attempted (written)
d=$OC_STATE_DIR

case "$1" in
    get)
        case "$2" in
            imagestream)
                calls=$(cat "$d/is.calls" 2>/dev/null || echo 0)
                calls=$((calls + 1))
                echo "$calls" >"$d/is.calls"
                fails_from=$(cat "$d/is.fails_from" 2>/dev/null || echo 0)
                if [ "$fails_from" -gt 0 ] && [ "$calls" -ge "$fails_from" ]; then
                    exit 1
                fi
                cat "$d/tags" 2>/dev/null
                exit 0
                ;;
            istag)
                tag=${3#*:}
                calls=$(cat "$d/istag.$tag.calls" 2>/dev/null || echo 0)
                case "$5" in
                    *dockerImageReference*)
                        calls=$((calls + 1))
                        echo "$calls" >"$d/istag.$tag.calls"
                        avail_at=$(cat "$d/istag.$tag.avail_at" 2>/dev/null || echo 0)
                        if [ "$calls" -gt "$avail_at" ]; then
                            cat "$d/istag.$tag.ref" 2>/dev/null
                            exit $?
                        fi
                        exit 1
                        ;;
                    *)
                        # oc get istag -o jsonpath='{.generation}/{.tag.generation}'
                        if [ -f "$d/istag.$tag.gens_refuse" ]; then
                            exit 1
                        fi
                        gens=$(cat "$d/istag.$tag.generations" 2>/dev/null) || gens=""
                        if [ -z "$gens" ]; then
                            echo "1/1"
                            exit 0
                        fi
                        pending=$(cat "$d/istag.$tag.gens_pending" 2>/dev/null || echo 999999)
                        if [ "$calls" -le "$pending" ]; then
                            echo "$gens"
                        else
                            requested=${gens#*/}
                            echo "$requested/$requested"
                        fi
                        exit 0
                        ;;
                esac
                ;;
        esac
        exit 1
        ;;
    image)
        if grep -qxF "$3" "$d/pullable" 2>/dev/null; then
            exit 0
        fi
        exit 1
        ;;
    import-image)
        printf '%s\n' "$*" >"$d/import.args"
        calls=$(cat "$d/import.calls" 2>/dev/null || echo 0)
        calls=$((calls + 1))
        echo "$calls" >"$d/import.calls"
        fails_first=$(cat "$d/import.fails_first" 2>/dev/null || echo 0)
        if [ "$calls" -le "$fails_first" ]; then
            exit 1
        fi
        exit 0
        ;;
esac
exit 1
"""

SLEEP_SCRIPT = "#!/bin/sh\nexit 0\n"


def load_functions():
    """Return the shell function definitions of deploy-oc.sh."""
    text = DEPLOY_OC.read_text()
    head = text.split("# Egress rules", 1)[0]
    functions = head[head.index("wait_for_imported_tags()") :]
    # Guard against extraction drift: the block must define everything the
    # tests exercise and must not contain the script's top-level statements.
    for name in ("wait_for_imported_tags", "verify_imported_image", "import_image"):
        assert f"{name}()" in functions
    assert "oc project" not in functions
    return functions


def run_functions(
    tmp_path,
    command,
    *,
    tags=("prod",),
    refs=None,
    pullable=(),
    refs_after=0,
    import_fails_first=0,
    imagestream_read_fails_from=0,
    generations=None,
    generations_pending_for=0,
    generations_refuse=(),
):
    """Run a shell command from deploy-oc.sh against a fake oc."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "tags").write_text(" ".join(tags) + "\n")
    for tag, ref in (refs or {}).items():
        (state / f"istag.{tag}.ref").write_text(ref + "\n")
        (state / f"istag.{tag}.avail_at").write_text(f"{refs_after}\n")
    for tag, pair in (generations or {}).items():
        (state / f"istag.{tag}.generations").write_text(pair + "\n")
        if generations_pending_for:
            (state / f"istag.{tag}.gens_pending").write_text(f"{generations_pending_for}\n")
    for tag in generations_refuse:
        (state / f"istag.{tag}.gens_refuse").write_text("\n")
    (state / "pullable").write_text("".join(f"{ref}\n" for ref in pullable))
    (state / "import.fails_first").write_text(f"{import_fails_first}\n")
    (state / "is.fails_from").write_text(f"{imagestream_read_fails_from}\n")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, script in (("oc", OC_SCRIPT), ("sleep", SLEEP_SCRIPT)):
        path = bin_dir / name
        path.write_text(script)
        path.chmod(0o755)

    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["OC_STATE_DIR"] = str(state)
    return subprocess.run(
        ["sh", "-c", load_functions() + "\n" + command],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def call_count(tmp_path, counter):
    """Return how often the fake oc recorded a call of the given kind."""
    path = tmp_path / "state" / counter
    return int(path.read_text()) if path.exists() else 0


def test_wait_passes_when_all_tags_reference_digests(tmp_path):
    proc = run_functions(tmp_path, "wait_for_imported_tags mr-cleanup", refs={"prod": DIGEST_REF})

    assert proc.returncode == 0
    assert call_count(tmp_path, "istag.prod.calls") == 1


def test_wait_fails_when_image_stream_has_no_tags(tmp_path):
    proc = run_functions(tmp_path, "wait_for_imported_tags mr-cleanup", tags=())

    assert proc.returncode == 1
    assert "Image stream mr-cleanup defines no tags" in proc.stdout


def test_wait_polls_until_reference_appears(tmp_path):
    proc = run_functions(
        tmp_path,
        "wait_for_imported_tags mr-cleanup",
        refs={"prod": DIGEST_REF},
        refs_after=3,
    )

    assert proc.returncode == 0
    assert call_count(tmp_path, "istag.prod.calls") == 4


def test_wait_rejects_reference_without_digest(tmp_path):
    proc = run_functions(tmp_path, "wait_for_imported_tags mr-cleanup", refs={"prod": "mr-cleanup:prod"})

    assert proc.returncode == 1
    assert "no current digest-pinned reference for tag(s): prod" in proc.stdout


def test_wait_reports_each_unresolved_tag(tmp_path):
    proc = run_functions(
        tmp_path,
        "wait_for_imported_tags mr-cleanup",
        tags=("prod", "stage"),
        refs={"prod": DIGEST_REF, "stage": "mr-cleanup:stage"},
    )

    assert proc.returncode == 1
    assert "tag(s): stage" in proc.stdout
    assert "tag(s): prod" not in proc.stdout


def test_wait_fails_while_requested_generation_is_pending(tmp_path):
    # An import that has not completed keeps the previous image in place,
    # so a digest alone must not pass the wait.
    proc = run_functions(
        tmp_path,
        "wait_for_imported_tags mr-cleanup",
        refs={"prod": DIGEST_REF},
        generations={"prod": "63/64"},
    )

    assert proc.returncode == 1
    assert "no current digest-pinned reference for tag(s): prod" in proc.stdout


def test_wait_passes_when_generation_catches_up(tmp_path):
    proc = run_functions(
        tmp_path,
        "wait_for_imported_tags mr-cleanup",
        refs={"prod": DIGEST_REF},
        generations={"prod": "63/64"},
        generations_pending_for=2,
    )

    assert proc.returncode == 0
    assert call_count(tmp_path, "istag.prod.calls") == 3


def test_wait_fails_when_generation_read_fails(tmp_path):
    # An unreadable generation must not let a digest pass as current.
    proc = run_functions(
        tmp_path,
        "wait_for_imported_tags mr-cleanup",
        refs={"prod": DIGEST_REF},
        generations_refuse=("prod",),
    )

    assert proc.returncode == 1
    assert "no current digest-pinned reference for tag(s): prod" in proc.stdout


def test_wait_fails_when_observed_generation_is_absent(tmp_path):
    proc = run_functions(
        tmp_path,
        "wait_for_imported_tags mr-cleanup",
        refs={"prod": DIGEST_REF},
        generations={"prod": "/64"},
    )

    assert proc.returncode == 1
    assert "no current digest-pinned reference for tag(s): prod" in proc.stdout


def test_wait_passes_when_no_generation_is_requested(tmp_path):
    # A tag that was only pushed has no import to wait for.
    proc = run_functions(
        tmp_path,
        "wait_for_imported_tags mr-cleanup",
        refs={"prod": DIGEST_REF},
        generations={"prod": "64/"},
    )

    assert proc.returncode == 0


def test_verify_passes_when_registry_serves_references(tmp_path):
    proc = run_functions(
        tmp_path,
        "verify_imported_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        pullable=(DIGEST_REF,),
    )

    assert proc.returncode == 0


def test_verify_fails_when_registry_pruned_the_digest(tmp_path):
    proc = run_functions(
        tmp_path,
        "verify_imported_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        pullable=(),
    )

    assert proc.returncode == 1
    assert "no pullable image for tag(s): prod" in proc.stdout
    assert "if the image is private" in proc.stdout


def test_verify_fails_when_image_stream_has_no_tags(tmp_path):
    proc = run_functions(tmp_path, "verify_imported_image mr-cleanup", tags=())

    assert proc.returncode == 1
    assert "Image stream mr-cleanup defines no tags" in proc.stdout


def test_verify_fails_when_tag_read_fails(tmp_path):
    # A failed image stream read must not let the verification pass silently.
    proc = run_functions(
        tmp_path,
        "verify_imported_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        pullable=(DIGEST_REF,),
        imagestream_read_fails_from=1,
    )

    assert proc.returncode == 1
    assert "Image stream mr-cleanup defines no tags" in proc.stdout


def test_verify_fails_when_tag_has_no_reference(tmp_path):
    # A tag whose ImageStreamTag cannot be read is treated as not pullable.
    proc = run_functions(
        tmp_path,
        "verify_imported_image mr-cleanup",
        refs={"stage": DIGEST_REF},
        pullable=(DIGEST_REF,),
    )

    assert proc.returncode == 1
    assert "no pullable image for tag(s): prod" in proc.stdout


def test_import_retries_when_wait_times_out(tmp_path):
    # The first wait cycle polls 30 times without seeing a reference; the
    # deployment must retry the whole import instead of aborting.
    proc = run_functions(
        tmp_path,
        "import_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        pullable=(DIGEST_REF,),
        refs_after=35,
    )

    assert proc.returncode == 0
    assert call_count(tmp_path, "import.calls") == 2
    # 30 reads in the first (timed-out) wait cycle, 6 in the second, 1 in verify
    assert call_count(tmp_path, "istag.prod.calls") == 37


def test_import_fails_when_reference_never_appears(tmp_path):
    proc = run_functions(
        tmp_path,
        "import_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        refs_after=9999,
    )

    assert proc.returncode == 1
    assert call_count(tmp_path, "import.calls") == 5
    assert "Failed to import image mr-cleanup after 5 attempts" in proc.stdout


def test_import_fails_when_digest_not_pullable(tmp_path):
    proc = run_functions(
        tmp_path,
        "import_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        pullable=(),
    )

    assert proc.returncode == 1
    assert call_count(tmp_path, "import.calls") == 5
    assert "no pullable image for tag(s): prod" in proc.stdout


def test_import_retries_when_import_command_fails(tmp_path):
    proc = run_functions(
        tmp_path,
        "import_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        pullable=(DIGEST_REF,),
        import_fails_first=2,
    )

    assert proc.returncode == 0
    assert call_count(tmp_path, "import.calls") == 3
    assert "Import failed, retrying" in proc.stdout


def test_import_fails_when_import_command_always_fails(tmp_path):
    proc = run_functions(
        tmp_path,
        "import_image mr-cleanup",
        refs={"prod": DIGEST_REF},
        pullable=(DIGEST_REF,),
        import_fails_first=99,
    )

    assert proc.returncode == 1
    assert call_count(tmp_path, "import.calls") == 5


def test_temporal_import_checks_all_sources_and_preserves_imagestream_args(tmp_path):
    refs = {
        "server": "docker.io/temporalio/server@sha256:abc",
        "admin-tools": "docker.io/temporalio/admin-tools@sha256:def",
        "postgres": "quay.io/sclorg/postgresql-16-c9s@sha256:123",
    }
    proc = run_functions(
        tmp_path, "import_image temporal", tags=tuple(refs), refs=refs, pullable=refs.values()
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (tmp_path / "state" / "import.args").read_text().strip() == "import-image temporal --all"
    assert all(call_count(tmp_path, f"istag.{tag}.calls") >= 2 for tag in refs)


def test_deploy_imports_temporal_before_starting_workloads():
    script = DEPLOY_OC.read_text()
    assert script.index("import_image temporal") < script.index("apply deployment-temporal-db.yml")
    assert script.index("import_image temporal") < script.index("oc create -f job-temporal-namespace.yml")
    controller = script.index("apply_temporal_tls_deployment deployment-triage-controller.yml")
    assert script.index("import_image beeai-agent") < controller
    renewal = script.index("temporal_tls_revision=$(sh scripts/create_temporal_tls_secret.sh")
    server = script.index("apply_temporal_tls_deployment deployment-temporal.yml")
    namespace_ready = script.index('oc wait --for=condition=complete "$temporal_namespace_job"')
    assert renewal < server < namespace_ready < controller
    assert script.count("apply cronjob-jira-issue-fetcher-sustaining.yml") == 1
