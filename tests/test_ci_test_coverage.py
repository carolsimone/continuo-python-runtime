"""Guard: every test in this repo is selected by a CI workflow.

A test that no workflow runs is a test that cannot fail. The risk is not today's
tests but tomorrow's: a new test directory, a new marker, or a new file with a
marker that an explicit file list in a workflow does not name. This guard fails
when that happens, so CI coverage cannot silently shrink.

It reads the workflow files as text on purpose: the assertions are about the
commands CI runs, and a YAML round trip would add nothing to them.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CI = (ROOT / ".github/workflows/ci.yml").read_text()
IMAGES = (ROOT / ".github/workflows/images.yml").read_text()
RELEASE = (ROOT / ".github/workflows/publish-pypi.yml").read_text()
# The image smoke steps live in ONE reusable workflow that images.yml (PR) and
# publish-pypi.yml (release) both call, so that is where the per-engine
# `VALIDATION_IMAGE_ENGINE` entries and `-m image` runs are.
SMOKE = (ROOT / ".github/workflows/image-smoke.yml").read_text()

# Directories that never hold this repo's own tests.
_SKIP_DIRS = {".git", ".venv", ".claude", ".worktrees", ".superpowers", "node_modules",
              "wheelhouse", "dist", "build", "__pycache__", ".mypy_cache", ".ruff_cache",
              ".pytest_cache"}
# pytest's own markers: they never route a test to a different CI step.
_BUILTIN_MARKS = {"parametrize", "skip", "skipif", "xfail", "usefixtures", "filterwarnings"}
# The custom markers pyproject declares, each of which a workflow must select.
_ROUTED_MARKS = {"integration", "image"}


def _test_files() -> list[Path]:
    found = []
    for pattern in ("test_*.py", "*_test.py"):
        for path in ROOT.rglob(pattern):
            if not any(part in _SKIP_DIRS for part in path.relative_to(ROOT).parts):
                found.append(path)
    return sorted(set(found))


def _test_roots() -> list[str]:
    """Each test root: the top-level tests/, contract/tests and adapters/<engine>/tests."""
    roots = ["tests", "contract/tests"]
    roots += sorted(f"adapters/{p.name}/tests" for p in (ROOT / "adapters").iterdir() if (p / "tests").is_dir())
    return roots


def test_every_test_file_lives_under_a_known_test_root():
    roots = tuple(f"{root}/" for root in _test_roots())
    stray = [str(p.relative_to(ROOT)) for p in _test_files()
             if not str(p.relative_to(ROOT)).startswith(roots)]
    assert not stray, (
        f"test files outside every test root CI runs: {stray}; move them under one of "
        f"{_test_roots()} or add their directory to .github/workflows/ci.yml and this guard"
    )


def _pytest_commands(workflow: str) -> list[str]:
    return [line.strip() for line in workflow.splitlines() if "uv run pytest" in line]


def _runs(root: str, *, marker_expr: str | None) -> bool:
    """Whether some ci.yml pytest command names *root* and (optionally) selects *marker_expr*."""
    for command in _pytest_commands(CI):
        if root in command.split() and (marker_expr is None or f"-m {marker_expr}" in command):
            return True
    return False


def test_every_test_root_is_run_by_ci():
    # The top-level tests/ is run bare (`pytest ...` uses testpaths = ["tests"]).
    for root in _test_roots():
        if root != "tests":
            assert _runs(root, marker_expr=None), (
                f"{root} is not named in any pytest command of .github/workflows/ci.yml"
            )


def test_root_unit_tests_are_run_by_ci():
    assert 'pytest --cov=continuo_python_runtime -m "not image and not integration"' in CI


def test_root_integration_tests_are_selected_by_marker_not_by_file_name():
    """An explicit file list silently drops every new integration test at the repo root."""
    assert "pytest tests -m integration" in CI, (
        "the root integration step must select by marker (`pytest tests -m integration`), "
        "not by a hard-coded list of files"
    )
    assert "tests/test_csv_readers_integration.py" not in CI


def test_every_adapter_runs_its_integration_tests_in_ci():
    for root in _test_roots():
        if not root.startswith("adapters/"):
            continue
        marked = any(
            re.search(r"pytest\.mark\.integration", p.read_text())
            for p in (ROOT / root).glob("test_*.py")
        )
        if marked:
            assert _runs(root, marker_expr="integration"), (
                f"{root} has integration-marked tests but no `pytest {root} -m integration` step in ci.yml"
            )


def test_every_adapter_runs_its_unit_tests_in_ci():
    for root in _test_roots():
        if root.startswith("adapters/"):
            assert _runs(root, marker_expr='"not integration"'), (
                f'{root} has no `pytest {root} -m "not integration"` step in ci.yml'
            )


def test_the_release_gate_runs_every_suite_in_a_process_of_its_own():
    """Each suite is a package named ``tests``, so two with a ``conftest.py`` both give the module
    ``tests.conftest``, and pytest stops before the first test when one process loads both."""
    suites = [
        [word for word in command.split() if word in _test_roots()] for command in _pytest_commands(RELEASE)
    ]
    assert sorted(suites) == sorted([root] for root in _test_roots()), (
        "publish-pypi.yml must run each of these in one `uv run pytest` command of its own: "
        f"{_test_roots()}; it runs {suites}"
    )


def test_image_tests_run_in_the_image_workflow_for_every_engine():
    engines = sorted(p.name for p in (ROOT / "adapters").iterdir() if (p / "tests").is_dir())
    for engine in engines:
        assert f"VALIDATION_IMAGE_ENGINE: {engine}" in SMOKE, (
            f"image-smoke.yml has no image smoke step for engine {engine!r}"
        )
    assert SMOKE.count("-m image") >= len(engines)


def _smoke_steps() -> list[str]:
    """The text of each step of image-smoke.yml, one entry per ``- name:``."""
    return re.split(r"\n(?=      - name: )", SMOKE)


def test_the_warehouse_check_runs_against_every_engines_real_warehouse():
    """Each engine's image proves warehouse_check passes against its stack and fails with exit 1."""
    engines = sorted(p.name for p in (ROOT / "adapters").iterdir() if (p / "tests").is_dir())
    for engine in engines:
        steps = [
            step for step in _smoke_steps()
            if f"if: inputs.engine == '{engine}'" in step and "-e VALIDATION_OP=warehouse_check" in step
        ]
        assert steps, f"image-smoke.yml runs no warehouse_check step for engine {engine!r}"
        step = steps[0]
        assert '"status":"success"' in step and 'test "$code" -eq 1' in step, (
            f"the warehouse_check step of engine {engine!r} must assert a pass and a failure"
        )
        assert '"reason":"warehouse_unreachable"' in step
        assert f"cannot connect to the warehouse (engine '{engine}')" in step, (
            f"the warehouse_check step of engine {engine!r} must assert the failure's message"
        )


def test_every_engines_smoke_node_runs_with_telemetry_and_its_spans_are_checked():
    """An image whose nodes write no telemetry still passes on rows alone, so the spans are asserted too."""
    engines = sorted(p.name for p in (ROOT / "adapters").iterdir() if (p / "tests").is_dir())
    steps = _smoke_steps()
    for engine in engines:
        (run,) = [step for step in steps if step.startswith(f"      - name: Run smoke node ({engine})")]
        assert "-e CONTINUO_NODE_TELEMETRY_FOLDER=/telemetry" in run, (
            f"the smoke node of engine {engine!r} runs without node telemetry"
        )
        assert '-v "$RUNNER_TEMP/node-telemetry:/telemetry"' in run
    checks = [i for i, step in enumerate(steps) if "node-telemetry/python-runtime-spans.jsonl" in step]
    assert len(checks) == 1, "image-smoke.yml must check the spans file in one step, for every engine"
    assert "\n        if:" not in steps[checks[0]], "the check of the spans must run for every engine"
    last_run = max(i for i, step in enumerate(steps) if "- name: Run smoke node (" in step)
    assert checks[0] > last_run, "the spans can only be checked once the node has run"


def test_the_image_workflow_runs_when_the_image_tests_or_pins_change():
    for path in ("tests/test_image_smoke_validation.py", "image-requirements-*.txt", "scripts/**"):
        assert f'"{path}"' in IMAGES, f"images.yml pull_request paths do not include {path}"


def test_every_custom_marker_in_use_is_routed_to_a_workflow():
    """A new marker would deselect its tests from the `not integration`/`not image` steps
    without any workflow selecting them: fail until CI knows about it."""
    used = set()
    for path in _test_files():
        used |= set(re.findall(r"pytest\.mark\.(\w+)", path.read_text()))
    custom = used - _BUILTIN_MARKS
    assert custom <= _ROUTED_MARKS, (
        f"markers {sorted(custom - _ROUTED_MARKS)} are used by tests but no CI step selects them; "
        f"route them in .github/workflows and add them to _ROUTED_MARKS here"
    )
