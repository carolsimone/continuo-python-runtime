"""Guard: the release pipeline keeps the properties that make a release verified.

publish-pypi.yml is one graph: package gate -> upload -> candidate images
(pushed by digest, untagged) -> verify each digest -> promote. These tests parse
the workflows and fail if an edit loosens an ordering that the safety of an
irreversible PyPI upload and of a consumer-pinned image tag depends on.
"""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
ENGINES = sorted(p.name for p in (ROOT / "adapters").iterdir() if (p / "tests").is_dir())
ARCHES = ["amd64", "arm64"]


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _needs(job: dict) -> set[str]:
    needs = job.get("needs", [])
    return {needs} if isinstance(needs, str) else set(needs)


RELEASE = _load("publish-pypi.yml")["jobs"]
PR = _load("images.yml")["jobs"]


def _triggers(name: str) -> dict:
    doc = _load(name)
    return doc.get("on") or doc[True]  # PyYAML reads the bare key `on` as True


@pytest.mark.parametrize(
    "jobs, job_name",
    [
        (PR, "verify-packages"), (PR, "build"), (PR, "smoke"),
        (RELEASE, "verify-packages"), (RELEASE, "preflight-build"), (RELEASE, "preflight-smoke"),
        (RELEASE, "candidate-build"), (RELEASE, "candidate-verify"),
    ],
)
def test_every_cell_runs_every_engine_on_both_architectures(jobs, job_name):
    matrix = jobs[job_name]["strategy"]["matrix"]
    assert sorted(matrix["engine"]) == ENGINES
    assert sorted(matrix["arch"]) == ARCHES, f"{job_name} must cover amd64 and arm64"
    assert jobs[job_name]["strategy"].get("fail-fast") is False


def test_promote_covers_every_engine():
    assert sorted(RELEASE["promote"]["strategy"]["matrix"]["engine"]) == ENGINES


def test_pr_and_release_paths_call_the_same_reusable_definitions():
    """The point of the refactor: one definition of 'the image works'."""
    assert PR["smoke"]["uses"] == RELEASE["candidate-verify"]["uses"] == RELEASE["preflight-smoke"]["uses"]
    assert PR["smoke"]["uses"].endswith("image-smoke.yml")
    assert PR["verify-packages"]["uses"] == RELEASE["verify-packages"]["uses"]
    assert PR["build"]["uses"] == RELEASE["preflight-build"]["uses"] == RELEASE["candidate-build"]["uses"]


def test_the_upload_needs_the_package_gate_and_the_full_image_smoke():
    needs = _needs(RELEASE["publish-packages"])
    assert {"verify-packages", "preflight-smoke"} <= needs


def test_candidates_are_only_built_after_the_upload():
    assert "publish-packages" in _needs(RELEASE["candidate-build"])


def test_a_candidate_is_verified_before_it_can_be_promoted():
    assert "candidate-build" in _needs(RELEASE["candidate-verify"])
    assert "candidate-verify" in _needs(RELEASE["promote"])


def test_every_upload_step_uploads_the_dist_artifact_and_nothing_rebuilds_it():
    steps = RELEASE["publish-packages"]["steps"]
    assert any(
        s.get("uses", "").startswith("actions/download-artifact") and s["with"]["name"] == "dist"
        for s in steps
    )
    publish = [s for s in steps if "pypi-publish" in s.get("uses", "")]
    assert publish and all(s["with"]["packages-dir"] == "dist" for s in publish)
    for name, job in RELEASE.items():
        built = [s for s in job.get("steps", []) if "uv build" in s.get("run", "")]
        assert (name == "prepare") == bool(built), f"only `prepare` may build packages (found in {name})"


def test_the_release_tag_is_written_only_by_promote():
    for name, job in RELEASE.items():
        creates = [s for s in job.get("steps", []) if "imagetools create" in s.get("run", "")]
        assert bool(creates) == (name == "promote"), f"`imagetools create` belongs in promote only, not {name}"


# Stands in for `docker buildx imagetools` and a registry that shows a new tag only
# after LATE reads. No registry in a test does that when asked. `show` holds how many
# reads are left, and is absent until the tag is created.
_FAKE_DOCKER = """#!/bin/sh
case "$3" in
  create) echo "$LATE" > "$RUNNER_TEMP/show" ;;
  inspect)
    left=$(cat "$RUNNER_TEMP/show" 2>/dev/null || echo 1)
    if [ "$left" -gt 0 ]; then
      if [ -f "$RUNNER_TEMP/show" ]; then echo $((left - 1)) > "$RUNNER_TEMP/show"; fi
      echo "ERROR: $TAG: not found" >&2
      exit 1
    fi
    case "$*" in
      *--raw*) echo '{"manifests": [
        {"digest": "sha256:a", "platform": {"os": "linux", "architecture": "amd64"}},
        {"digest": "sha256:b", "platform": {"os": "linux", "architecture": "arm64"}}]}' ;;
      *) echo '{"digest": "sha256:index"}' ;;
    esac ;;
esac
"""


@pytest.mark.parametrize("late, promoted", [(0, True), (3, True), (1000, False)])
def test_promote_waits_until_the_registry_shows_the_new_tag(tmp_path, late, promoted):
    (step,) = [s for s in RELEASE["promote"]["steps"] if "imagetools create" in s.get("run", "")]
    commands = tmp_path / "bin"
    commands.mkdir()
    for name, text in {"docker": _FAKE_DOCKER, "sleep": "#!/bin/sh\n"}.items():
        (commands / name).write_text(text)
        (commands / name).chmod(0o755)
    for arch, digest in {"amd64": "sha256:a", "arm64": "sha256:b"}.items():
        folder = tmp_path / "digests" / f"candidate-postgres-{arch}"
        folder.mkdir(parents=True)
        (folder / "digest").write_text(digest)
    summary = tmp_path / "summary"
    done = subprocess.run(
        ["bash", "-c", step["run"]], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        env={
            "PATH": f"{commands}:{os.environ['PATH']}", "RUNNER_TEMP": str(tmp_path), "LATE": str(late),
            "GITHUB_STEP_SUMMARY": str(summary), "PUSH": "true", "ENGINE": "postgres",
            "IMAGE_NAME": "ghcr.io/x/runtime-postgres", "TAG": "v1.2.3",
        },
    )
    assert (done.returncode == 0) == promoted, done.stderr
    if promoted:
        assert "ghcr.io/x/runtime-postgres:v1.2.3@sha256:index" in summary.read_text()
    else:
        assert "v1.2.3: not found" in done.stdout + done.stderr


def test_candidates_are_pushed_by_digest_never_by_tag():
    steps = _load("image-build.yml")["jobs"]["build"]["steps"]
    pushing = [s for s in steps if s.get("id") == "push"]
    assert len(pushing) == 1
    with_ = pushing[0]["with"]
    assert "push-by-digest=true" in with_["outputs"] and "push=true" in with_["outputs"]
    assert "tags" not in with_ and "push" not in with_, "a candidate must carry no tag"
    # Every other build step stays local (tarball).
    others = [s for s in steps if "build-push-action" in s.get("uses", "") and s is not pushing[0]]
    assert others and all(s["with"].get("load") is True and "push" not in s["with"] for s in others)


def test_rehearsals_build_images_from_testpypi_and_real_tags_from_pypi():
    text = (WORKFLOWS / "publish-pypi.yml").read_text()
    assert "wheel_source=testpypi" in text and "wheel_source=pypi" in text


def test_every_image_installs_its_pins_through_install_image_pins():
    """scripts/install_image_pins.py owns the per-source installs (tested in
    tests/test_install_image_pins.py), including the retry of an index that
    lags its own upload. A pip install of the pins written into a Dockerfile
    would bypass both."""
    for engine in ENGINES:
        dockerfile = (ROOT / f"Dockerfile.{engine}").read_text()
        assert "COPY scripts/install_image_pins.py /tmp/install_image_pins.py" in dockerfile
        assert (
            f'python /tmp/install_image_pins.py --source "$WHEEL_SOURCE" --adapter {engine}'
            " --requirements /tmp/req.txt --wheelhouse /tmp/wheelhouse"
        ) in dockerfile
        assert "pip install" not in dockerfile
        assert "--extra-index-url" not in dockerfile


def test_the_index_probe_never_reuses_a_cached_index_page():
    """pip caches the simple index for the 600s the index asks for: a stale first
    fetch would be replayed for the whole 10 minute polling budget."""
    run = next(
        s["run"] for s in _load("image-build.yml")["jobs"]["build"]["steps"]
        if "Wait until the pinned versions" in s.get("name", "")
    )
    pulls = [line for line in run.splitlines() if "pip download" in line]
    assert len(pulls) == 2 and all("--no-cache-dir" in line for line in pulls)


def test_tags_trigger_the_release_pipeline_but_not_the_pr_workflow():
    assert "tags" in _triggers("publish-pypi.yml")["push"]
    assert "workflow_dispatch" in _triggers("publish-pypi.yml")
    assert "push" not in _triggers("images.yml"), "images.yml is the PR path; releases are publish-pypi.yml"


def test_the_github_release_waits_for_the_release_pipeline_only():
    text = (WORKFLOWS / "release.yml").read_text()
    assert 'wait_for "publish-pypi.yml"' in text
    # A -test rehearsal on the same commit shares head_sha and event=push.
    assert "&branch=${TAG}" in text, "the poll must select this tag's run, not a rehearsal's"
    assert 'wait_for "images.yml"' not in text, "images.yml no longer runs on tags; waiting on it would hang"
