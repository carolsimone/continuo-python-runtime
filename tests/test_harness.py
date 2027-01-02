"""Tests for the harness: script dispatch, sentinel envelope, error taxonomy."""

import json
import logging
import sys
from pathlib import Path

import pyarrow as pa
import pytest

from continuo_python_runtime.contract.loader import load_contract_dir
from continuo_python_runtime.errors import ContractError, ScriptError
from continuo_python_runtime.harness import (
    ensure_import_paths,
    load_script,
    run_node,
    select_node,
)
from tests.conftest import NODE_T, NODE_T_BOUND, FakeAppendAdapter, FakeWarehouseAdapter
from tests.odcs_builder import write_contract


def _env(repo):
    return {
        "NODE_ID": "python-node.svc.analytics.t",
        "TABLE_NAME": "t",
        "TARGET_SCHEMA": "analytics",
        "CONTRACT_DIR": str(repo / "contracts"),
        "APP_ROOT": str(repo),
    }


def test_success_emits_single_sentinel_block(harness_repo, capsys):
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1, 2]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    body = json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])
    assert body["status"] == "success"
    assert ad.loaded[0:2] == ("analytics", "t")
    assert ad.loads[0]["columns"] == [{"name": "id", "type": "INTEGER", "nullable": False}]


SMOKE_NODE = Path(__file__).resolve().parent / "smoke" / "node_smoke"


def test_run_node_runs_the_smoke_node_from_its_odcs_file(capsys):
    """The image smoke node's folder, run as the image runs it: one ODCS file, one script."""
    env = {
        "NODE_ID": "python-node.svc.analytics.smoke",
        "TABLE_NAME": "smoke",
        "TARGET_SCHEMA": "analytics",
        "CONTRACT_DIR": str(SMOKE_NODE / "contracts"),
        "APP_ROOT": str(SMOKE_NODE),
    }
    adapter = FakeWarehouseAdapter({"select id from analytics.src": pa.table({"id": [1, 2, 3]})})
    assert run_node(env, adapter=adapter) == 0
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    body = json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])
    assert body["status"] == "success"
    assert body["message"] == "rows=3"
    assert adapter.loaded[:2] == ("analytics", "smoke")
    assert adapter.loaded[2].num_rows == 3


def test_the_harness_runs_a_node_whose_baked_contract_has_bindings(harness_repo, capsys):
    write_contract(harness_repo / "contracts", **NODE_T_BOUND)
    table = pa.table({"id": [1, 2], "note": ["a", "b"]})
    ad = FakeWarehouseAdapter({"select id from analytics.a": table})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    out = capsys.readouterr().out
    body = json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])
    assert body["status"] == "success"
    assert ad.loaded[0:2] == ("analytics", "t")
    assert ad.loaded[2].num_rows == 2


def test_script_print_cannot_corrupt_stdout(harness_repo, capsys):
    (harness_repo / "scripts" / "t.py").write_text(
        "def run(ctx):\n    print('noise')\n    return ctx.read('ids')\n"
    )
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    run_node(_env(harness_repo), adapter=ad)
    out = capsys.readouterr().out
    assert "noise" not in out


def test_a_print_while_the_result_is_converted_cannot_corrupt_stdout(harness_repo, capsys):
    # The result is the script's own object, so its code runs when it becomes an Arrow table.
    (harness_repo / "scripts" / "t.py").write_text(
        "class Lazy:\n"
        "    def __init__(self, table):\n        self.table = table\n"
        "    def __arrow_c_stream__(self, requested_schema=None):\n"
        "        print('noise')\n        return self.table.__arrow_c_stream__(requested_schema)\n\n"
        "def run(ctx):\n    return Lazy(ctx.read('ids'))\n"
    )
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    assert "noise" not in capsys.readouterr().out


def test_unknown_node_id_is_contract_error(harness_repo, capsys):
    env = _env(harness_repo) | {"NODE_ID": "python-node.svc.analytics.nope"}
    assert run_node(env, adapter=FakeWarehouseAdapter()) == 1
    assert '"message":"ContractError:' in capsys.readouterr().out


def test_conform_violation_is_conform_error(harness_repo, capsys):
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"wrong": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 1
    assert '"message":"ConformError:' in capsys.readouterr().out
    assert ad.loaded is None


def test_script_exception_is_script_error(harness_repo, capsys):
    (harness_repo / "scripts" / "t.py").write_text("def run(ctx):\n    raise ValueError('x')\n")
    assert run_node(_env(harness_repo), adapter=FakeWarehouseAdapter()) == 1
    assert '"message":"ScriptError:' in capsys.readouterr().out


def test_load_failure_is_load_error(harness_repo, capsys):
    class BadLoad(FakeWarehouseAdapter):
        def load(self, schema, table, data, **contract):
            raise RuntimeError("disk full")

    ad = BadLoad({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 1
    assert '"message":"LoadError:' in capsys.readouterr().out


# --- additional coverage for the clarifications ---


def test_missing_required_env_key_is_contract_error(harness_repo, capsys):
    env = _env(harness_repo)
    del env["TABLE_NAME"]
    assert run_node(env, adapter=FakeWarehouseAdapter()) == 1
    out = capsys.readouterr().out
    assert '"message":"ContractError:' in out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1


def test_undeclared_read_is_read_error_not_script_error(harness_repo, capsys):
    (harness_repo / "scripts" / "t.py").write_text(
        "def run(ctx):\n    return ctx.read('nope')\n"
    )
    assert run_node(_env(harness_repo), adapter=FakeWarehouseAdapter()) == 1
    out = capsys.readouterr().out
    assert '"message":"ReadError:' in out


def test_select_node_matches_trailing_two_segments(harness_repo):
    nodes = load_contract_dir(harness_repo / "contracts")
    node = select_node(nodes, "anything.here.analytics.t")
    assert node.schema == "analytics"
    assert node.table == "t"


def test_select_node_too_few_segments_is_contract_error(harness_repo):
    nodes = load_contract_dir(harness_repo / "contracts")
    with pytest.raises(ContractError):
        select_node(nodes, "t")


def test_select_node_unknown_lists_available(harness_repo):
    nodes = load_contract_dir(harness_repo / "contracts")
    with pytest.raises(ContractError, match="analytics.t"):
        select_node(nodes, "x.y.nope.nope")


def test_load_script_missing_file_is_contract_error(harness_repo):
    nodes = load_contract_dir(harness_repo / "contracts")
    node = nodes[0]
    (harness_repo / "scripts" / "t.py").unlink()
    with pytest.raises(ContractError):
        load_script(node, harness_repo)


def test_load_script_without_run_is_script_error(harness_repo):
    nodes = load_contract_dir(harness_repo / "contracts")
    node = nodes[0]
    (harness_repo / "scripts" / "t.py").write_text("x = 1\n")
    with pytest.raises(ScriptError):
        load_script(node, harness_repo)


def test_load_script_rejects_absolute_path(harness_repo, node_fixture):
    import dataclasses

    node = dataclasses.replace(node_fixture, script=str(harness_repo / "scripts" / "t.py"))
    with pytest.raises(ContractError):
        load_script(node, harness_repo)


def test_app_root_defaults_to_contract_dir_parent(harness_repo, capsys):
    env = _env(harness_repo)
    del env["APP_ROOT"]
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(env, adapter=ad) == 0


def test_build_adapter_uses_discovery_seam(monkeypatch, harness_repo):
    import continuo_python_runtime.harness as harness_mod

    class DummyAdapter(FakeWarehouseAdapter):
        @classmethod
        def from_env(cls):
            return cls({"select id from analytics.a": pa.table({"id": [1]})})

    monkeypatch.setattr(
        harness_mod,
        "discover_adapter",
        lambda: ("dummy", DummyAdapter),
    )
    assert run_node(_env(harness_repo)) == 0


def test_script_import_syntax_error_emits_single_sentinel_block(harness_repo, capsys):
    (harness_repo / "scripts" / "t.py").write_text("def run(ctx:\n    return 1\n")
    assert run_node(_env(harness_repo), adapter=FakeWarehouseAdapter()) == 1
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    body = json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])
    assert body["message"].startswith("ScriptError:")


def test_script_import_time_exception_emits_single_sentinel_block(harness_repo, capsys):
    (harness_repo / "scripts" / "t.py").write_text(
        "raise RuntimeError('boom at import')\n"
    )
    assert run_node(_env(harness_repo), adapter=FakeWarehouseAdapter()) == 1
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    body = json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])
    assert body["message"].startswith("ScriptError:")


def test_unexpected_exception_still_emits_single_sentinel_block(
    monkeypatch, harness_repo, capsys
):
    import continuo_python_runtime.harness as harness_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("totally unexpected")

    monkeypatch.setattr(harness_mod, "conform", _boom)
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 1
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    body = json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])
    assert body["message"].startswith("ScriptError: unexpected failure:")


def test_module_level_print_does_not_reach_stdout(harness_repo, capsys):
    (harness_repo / "scripts" / "t.py").write_text(
        "print('module-level noise')\n\n\ndef run(ctx):\n    return ctx.read('ids')\n"
    )
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    run_node(_env(harness_repo), adapter=ad)
    out = capsys.readouterr().out
    assert "module-level noise" not in out


def test_missing_required_warehouse_env_is_load_error(monkeypatch, harness_repo, capsys):
    import continuo_python_runtime.harness as harness_mod

    class DummyAdapter(FakeWarehouseAdapter):
        @classmethod
        def required_env(cls):
            return ["WAREHOUSE_HOST", "WAREHOUSE_PASSWORD"]

        @classmethod
        def from_env(cls):
            return cls()

    monkeypatch.setattr(
        harness_mod, "discover_adapter", lambda: ("dummy", DummyAdapter)
    )
    monkeypatch.delenv("WAREHOUSE_HOST", raising=False)
    monkeypatch.delenv("WAREHOUSE_PASSWORD", raising=False)

    assert run_node(_env(harness_repo)) == 1
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    body = json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])
    assert body["message"].startswith("LoadError:")
    assert "WAREHOUSE_HOST" in body["message"]
    assert "WAREHOUSE_PASSWORD" in body["message"]


def test_adapter_close_called_on_success(harness_repo, capsys):
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    assert ad.closed is True


def test_adapter_close_called_on_failure(harness_repo, capsys):
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"wrong": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 1
    assert ad.closed is True


@pytest.mark.parametrize("mode, adapter_class, config_of", [
    ("replace", FakeWarehouseAdapter, lambda ad: ad.loads[0]["config"]),
    ("append", FakeAppendAdapter, lambda ad: ad.ensured_config),
])
def test_harness_passes_node_config_to_the_call_that_builds_the_table(mode, adapter_class, config_of, tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "t.py").write_text("def run(ctx):\n    return ctx.read('ids')\n")
    write_contract(tmp_path / "contracts", **NODE_T, mode_type=mode, config={"indexes": [{"columns": ["id"]}]})
    ad = adapter_class({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(tmp_path), adapter=ad) == 0
    assert config_of(ad) == {"indexes": [{"columns": ["id"]}]}


def test_a_value_error_from_load_surfaces_as_load_error(harness_repo, capsys):
    """A ValueError from an adapter's config validation surfaces as LoadError.

    This is the runtime fail-closed behavior: load's config rejection is a
    plain ValueError, and run_node's try/except around the write converts any
    non-HarnessError into LoadError for the sentinel block.
    """
    class BadConfigAdapter(FakeWarehouseAdapter):
        def load(self, schema, table, data, *, columns, config, views=()):
            raise ValueError("unrecognized config key: 'sortkey'")

    ad = BadConfigAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 1
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    assert '"message":"LoadError:' in out
    assert "sortkey" in out


# --- config is validated before the script runs, not after ---


def _repo_with_config(tmp_path, config, marker):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "t.py").write_text(
        "import pathlib\n\n\n"
        "def run(ctx):\n"
        f"    pathlib.Path({str(marker)!r}).write_text('ran')\n"
        "    return ctx.read('ids')\n"
    )
    write_contract(tmp_path / "contracts", **NODE_T, config=config)
    return tmp_path


class _ConfigCheckingAdapter(FakeWarehouseAdapter):
    """Fake whose validate_config rejects the singular-`index` typo, as postgres does."""

    validated = None

    @classmethod
    def validate_config(cls, config, column_names):
        _ConfigCheckingAdapter.validated = (config, column_names)
        for key in config or {}:
            if key != "indexes":
                raise ValueError(f"unrecognized config key: {key!r}")


def test_bad_config_fails_before_the_script_runs(tmp_path, capsys):
    """A `config: {index: [...]}` typo must not burn the whole node run first."""
    marker = tmp_path / "script-ran"
    repo = _repo_with_config(tmp_path, {"index": [{"columns": ["id"]}]}, marker)
    ad = _ConfigCheckingAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(repo), adapter=ad) == 1
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    assert '"message":"LoadError:' in out
    assert "index" in out
    assert not marker.exists(), "script ran despite an invalid config"
    assert ad.ensured is None and ad.loaded is None


def test_valid_config_is_validated_against_the_declared_columns(tmp_path, capsys):
    marker = tmp_path / "script-ran"
    repo = _repo_with_config(tmp_path, {"indexes": [{"columns": ["id"]}]}, marker)
    ad = _ConfigCheckingAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(repo), adapter=ad) == 0
    assert _ConfigCheckingAdapter.validated == (
        {"indexes": [{"columns": ["id"]}]}, ["id"]
    )
    assert marker.exists()


def test_adapter_without_validate_config_still_runs(tmp_path, capsys):
    """The early tripwire is optional; ensure_table remains the enforcement point."""
    marker = tmp_path / "script-ran"
    repo = _repo_with_config(tmp_path, {"indexes": [{"columns": ["id"]}]}, marker)
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert not hasattr(ad, "validate_config")
    assert run_node(_env(repo), adapter=ad) == 0


# --- the runtime does not re-run the read-shape gate ---


def _repo_with_read(tmp_path, sql, **fields):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "t.py").write_text(
        "def run(ctx):\n    return ctx.read('ids')\n"
    )
    write_contract(tmp_path / "contracts", **{**NODE_T, "reads": {"ids": sql}, **fields})
    return tmp_path


@pytest.mark.parametrize("sql", [
    "select id from analytics.a where a ~ 'x'",          # postgres regex match
    "select id from analytics.a where data @> '{\"k\":1}'",  # jsonb containment
])
def test_dialect_specific_read_does_not_fail_at_container_start(tmp_path, sql, capsys):
    """A read CI accepted under --dialect postgres must not be re-judged neutrally.

    --dialect reaches validate/pack/hash but not run_node, which would
    otherwise re-parse every read with sqlglot's stricter dialect-neutral
    grammar at container start -- turning ordinary postgres into a node that
    fails on every run after a green release.
    """
    repo = _repo_with_read(tmp_path, sql)
    ad = FakeWarehouseAdapter({sql: pa.table({"id": [1]})})
    assert run_node(_env(repo), adapter=ad) == 0


def test_runtime_still_rejects_a_structurally_invalid_contract(tmp_path, capsys):
    """Only the reads checks are skipped; every other loader rule still runs."""
    repo = _repo_with_read(tmp_path, "select id from analytics.a", criticality="WHENEVER")
    assert run_node(_env(repo), adapter=FakeWarehouseAdapter()) == 1
    out = capsys.readouterr().out
    assert '"message":"ContractError:' in out
    assert "criticality" in out


def test_runtime_still_rejects_an_empty_reads_map(tmp_path, capsys):
    """An empty `readQueries` is refused: the skipped checks do not include the shape of the reads."""
    repo = _repo_with_read(tmp_path, "select id from analytics.a", reads={})
    assert run_node(_env(repo), adapter=FakeWarehouseAdapter()) == 1
    out = capsys.readouterr().out
    assert '"message":"ContractError:' in out
    assert "readQueries" in out


# --- in-repo import closure must be importable at run time ---
#
# CI folds the transitive in-repo import closure into `shared_code_hash`, so a
# node script is expected to import its shared helpers. `exec_module` alone
# puts neither the repo root nor the script's own directory on `sys.path`, so
# without the harness's explicit insertion every one of these scripts dies at
# import time in production — while passing under pytest, which adds the
# rootdir to `sys.path` itself. Both forms are covered because `closure.py`
# resolves names against exactly these two roots (repo_root, then the
# importing file's directory).
#
# The insertion is process-global; tests/conftest.py's autouse
# isolated_import_state fixture undoes it (and evicts the helper modules
# loaded through it) after every test in this suite.


def test_script_can_import_sibling_helper(harness_repo, capsys):
    """`import helpers` — the script's own directory must be importable."""
    (harness_repo / "scripts" / "helpers.py").write_text(
        "def only_ids(table):\n    return table.select(['id'])\n"
    )
    (harness_repo / "scripts" / "t.py").write_text(
        "import helpers\n\n\ndef run(ctx):\n    return helpers.only_ids(ctx.read('ids'))\n"
    )
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1, 2]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    assert ad.loaded[2].num_rows == 2


def test_script_can_import_package_qualified_helper(harness_repo, capsys):
    """`import scripts.helpers` — the repo root must be importable too."""
    (harness_repo / "scripts" / "__init__.py").write_text("")
    (harness_repo / "scripts" / "helpers.py").write_text(
        "def only_ids(table):\n    return table.select(['id'])\n"
    )
    (harness_repo / "scripts" / "t.py").write_text(
        "import scripts.helpers\n\n\n"
        "def run(ctx):\n    return scripts.helpers.only_ids(ctx.read('ids'))\n"
    )
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1, 2]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    assert ad.loaded[2].num_rows == 2


def test_script_can_import_helper_from_a_sibling_directory(harness_repo, capsys):
    """A helper in a `lib/` package outside `scripts/` resolves via the repo root."""
    (harness_repo / "lib").mkdir()
    (harness_repo / "lib" / "__init__.py").write_text("")
    (harness_repo / "lib" / "shared.py").write_text(
        "def only_ids(table):\n    return table.select(['id'])\n"
    )
    (harness_repo / "scripts" / "t.py").write_text(
        "from lib.shared import only_ids\n\n\n"
        "def run(ctx):\n    return only_ids(ctx.read('ids'))\n"
    )
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1, 2]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    assert ad.loaded[2].num_rows == 2


def test_deferred_import_inside_run_still_resolves(harness_repo, capsys):
    """The path entries survive past import time: `run()` may import lazily."""
    (harness_repo / "scripts" / "helpers.py").write_text(
        "def only_ids(table):\n    return table.select(['id'])\n"
    )
    (harness_repo / "scripts" / "t.py").write_text(
        "def run(ctx):\n"
        "    import helpers\n"
        "    return helpers.only_ids(ctx.read('ids'))\n"
    )
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1, 2]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0
    assert ad.loaded[2].num_rows == 2


def _helper_identity_repo(repo, marker):
    (repo / "scripts" / "helpers.py").write_text(f"MARKER = {marker!r}\n")
    (repo / "scripts" / "t.py").write_text(
        "import helpers\n\n\n"
        "def run(ctx):\n"
        f"    assert helpers.MARKER == {marker!r}, helpers.MARKER\n"
        "    return ctx.read('ids')\n"
    )


@pytest.mark.parametrize("marker", ["first", "second"])
def test_a_helper_module_is_never_shared_between_two_repos(harness_repo, marker, capsys):
    """Regression pin for the autouse isolation fixture, not for the harness.

    Two runs, two tmp_path repos, one plain module name. Without the fixture's
    sys.modules eviction the second run would import the first repo's
    `helpers` out of the cache and trip the script's own assert — the exact
    cross-contamination the process-global sys.path insertion enables under
    pytest but not in a container.
    """
    _helper_identity_repo(harness_repo, marker)
    ad = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    assert run_node(_env(harness_repo), adapter=ad) == 0, capsys.readouterr().out


def test_load_script_puts_repo_root_and_script_dir_on_sys_path(harness_repo):
    """Both roots land at the front, repo root first — closure.py's own order."""
    import sys

    nodes = load_contract_dir(harness_repo / "contracts")
    load_script(nodes[0], harness_repo)
    assert sys.path[0] == str(harness_repo)
    assert sys.path[1] == str(harness_repo / "scripts")


def test_load_script_does_not_duplicate_sys_path_entries(harness_repo):
    """Re-entry is idempotent: no unbounded sys.path growth."""
    import sys

    nodes = load_contract_dir(harness_repo / "contracts")
    load_script(nodes[0], harness_repo)
    after_first = list(sys.path)
    load_script(nodes[0], harness_repo)
    assert sys.path == after_first


# --- ensure_import_paths ordering (P1-4) ---
#
# The shipped images set PYTHONPATH=/app, so repo_root is *always* already on
# sys.path when this runs -- "insert only if absent" is not enough. The
# resulting order must be repo_root-then-script_dir unconditionally, matching
# closure.py's fixed (repo_root, script_dir) search-root order (see that
# module's docstring). Otherwise a repo with helpers.py at both the root and
# next to the script hashes one file and executes the other.


def test_ensure_import_paths_repo_root_already_present_still_goes_first(tmp_path):
    """Simulates PYTHONPATH=/app: repo_root is on sys.path before the call."""
    repo_root = tmp_path / "repo"
    script_dir = repo_root / "scripts"
    script_dir.mkdir(parents=True)
    sys.path.insert(0, str(repo_root.resolve()))

    ensure_import_paths(repo_root, script_dir)

    assert sys.path.index(str(repo_root.resolve())) < sys.path.index(str(script_dir.resolve()))


def test_ensure_import_paths_script_dir_already_present_repo_root_still_first(tmp_path):
    repo_root = tmp_path / "repo"
    script_dir = repo_root / "scripts"
    script_dir.mkdir(parents=True)
    sys.path.insert(0, str(script_dir.resolve()))

    ensure_import_paths(repo_root, script_dir)

    assert sys.path.index(str(repo_root.resolve())) < sys.path.index(str(script_dir.resolve()))


def test_ensure_import_paths_both_already_present_in_wrong_order_is_corrected(tmp_path):
    """Both roots pre-present, script_dir ahead of repo_root -- the exact shape
    a prior buggy call (or a container with a stale sys.path) would leave."""
    repo_root = tmp_path / "repo"
    script_dir = repo_root / "scripts"
    script_dir.mkdir(parents=True)
    sys.path.insert(0, str(repo_root.resolve()))
    sys.path.insert(0, str(script_dir.resolve()))
    assert sys.path.index(str(script_dir.resolve())) < sys.path.index(str(repo_root.resolve()))

    ensure_import_paths(repo_root, script_dir)

    assert sys.path.index(str(repo_root.resolve())) < sys.path.index(str(script_dir.resolve()))


def test_ensure_import_paths_is_idempotent(tmp_path):
    """Calling twice must not grow sys.path or duplicate either entry."""
    repo_root = tmp_path / "repo"
    script_dir = repo_root / "scripts"
    script_dir.mkdir(parents=True)

    ensure_import_paths(repo_root, script_dir)
    after_first = list(sys.path)
    ensure_import_paths(repo_root, script_dir)

    assert sys.path == after_first
    assert sys.path.count(str(repo_root.resolve())) == 1
    assert sys.path.count(str(script_dir.resolve())) == 1


# --- python-csv nodes: run_node dispatches on node.kind, never touches load_script ---


def test_run_node_on_csv_node_never_calls_load_script(monkeypatch, tmp_path, capsys):
    """A python-csv node must be produced via produce_csv, not load_script/execute_script."""
    import continuo_python_runtime.harness as harness_mod
    from continuo_python_runtime.csv_source import CsvSourceReader

    class LocalFileReader(CsvSourceReader):
        def __init__(self, body: bytes):
            self.body = body

        def fetch_header_line(self, uri):
            return self.body.split(b"\n", 1)[0].decode()

        def fetch(self, uri, dest):
            dest.write_bytes(self.body)
            return dest

    def _boom_if_called(*args, **kwargs):
        raise AssertionError("load_script must not be called for a python-csv node")

    monkeypatch.setattr(harness_mod, "load_script", _boom_if_called)

    write_contract(
        tmp_path / "contracts",
        schema="analytics", table="orders_csv", owner="m", schedule="daily",
        criticality="SECONDARY", kind="python-csv", reads={"csv": "s3://drops/orders.csv"},
        output_columns=[
            {"name": "order_id", "type": "INTEGER", "nullable": False},
            {"name": "amount", "type": "DOUBLE PRECISION"},
        ],
    )

    env = {
        "NODE_ID": "python-csv.svc.analytics.orders_csv",
        "TABLE_NAME": "orders_csv",
        "TARGET_SCHEMA": "analytics",
        "CONTRACT_DIR": str(tmp_path / "contracts"),
        "APP_ROOT": str(tmp_path),
    }
    ad = FakeWarehouseAdapter()
    reader = LocalFileReader(b"order_id,amount\n1,10.5\n2,20.0\n")

    assert run_node(env, adapter=ad, reader=reader) == 0
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    assert ad.loads[0]["config"] == {}
    assert ad.loaded is not None
    assert ad.loaded[0:2] == ("analytics", "orders_csv")
    assert ad.loaded[2].num_rows == 2


def test_adapter_construction_failure_emits_single_load_error_block(monkeypatch, harness_repo, capsys):
    import continuo_python_runtime.harness as harness_mod

    class BoomAdapterDiscoveryError(Exception):
        pass

    def _raise():
        raise BoomAdapterDiscoveryError("no adapter installed")

    monkeypatch.setattr(harness_mod, "build_adapter", _raise)

    assert run_node(_env(harness_repo)) == 1
    out = capsys.readouterr().out
    assert out.count("===CONTINUO_VALIDATION_RESULT_BEGIN===") == 1
    assert '"message":"LoadError:' in out


# --- every failure is logged, not only printed in the result block -----------
#
# The executor cuts the result block out of the pod log before it stores the
# log, so a failure that is only printed in the block is missing from the
# stored log.

_LIBPQ_REFUSED = (
    'connection to server at "continuo-pg-rw" (10.43.101.94), port 5432 failed: '
    "Connection refused\n\tIs the server running on that host and accepting TCP/IP connections?\n"
)


class _OperationalError(Exception):
    """Stands in for the driver's own error class (psycopg2.OperationalError)."""


def _harness_errors(caplog):
    return [
        r for r in caplog.records
        if r.name == "continuo_python_runtime.harness" and r.levelno == logging.ERROR
    ]


def test_a_refused_warehouse_connection_is_logged_with_its_cause(monkeypatch, harness_repo, capsys, caplog):
    import continuo_python_runtime.harness as harness_mod

    refused = _OperationalError(_LIBPQ_REFUSED)

    class RefusedAdapter(FakeWarehouseAdapter):
        @classmethod
        def from_env(cls):
            raise refused

    monkeypatch.setattr(harness_mod, "discover_adapter", lambda: ("dummy", RefusedAdapter))
    caplog.set_level(logging.INFO)

    assert run_node(_env(harness_repo)) == 1

    errors = _harness_errors(caplog)
    assert len(errors) == 1
    assert (
        "LoadError: adapter construction failed: connection to server at \"continuo-pg-rw\" "
        "(10.43.101.94), port 5432 failed: Connection refused" in errors[0].getMessage()
    )
    assert errors[0].exc_info is not None and errors[0].exc_info[1].__cause__ is refused
    assert _sentinel_body(capsys.readouterr().out)["message"].startswith(
        "LoadError: adapter construction failed:"
    )


def _write_failure(repo):
    class BadLoad(FakeWarehouseAdapter):
        def load(self, schema, table, data, **contract):
            raise RuntimeError("disk full")

    return BadLoad({"select id from analytics.a": pa.table({"id": [1]})})


def _unknown_node(repo):
    return FakeWarehouseAdapter()


def _undeclared_read(repo):
    (repo / "scripts" / "t.py").write_text("def run(ctx):\n    return ctx.read('nope')\n")
    return FakeWarehouseAdapter()


def _script_raises(repo):
    (repo / "scripts" / "t.py").write_text("def run(ctx):\n    raise ValueError('x')\n")
    return FakeWarehouseAdapter()


def _conform_violation(repo):
    return FakeWarehouseAdapter({"select id from analytics.a": pa.table({"wrong": [1]})})


@pytest.mark.parametrize("arrange, node_id, error_class", [
    (_unknown_node, "python-node.svc.analytics.nope", "ContractError"),
    (_undeclared_read, None, "ReadError"),
    (_script_raises, None, "ScriptError"),
    (_conform_violation, None, "ConformError"),
    (_write_failure, None, "LoadError"),
])
def test_every_harness_error_is_logged_with_the_result_block_message(
    harness_repo, capsys, caplog, arrange, node_id, error_class
):
    adapter = arrange(harness_repo)
    env = _env(harness_repo) | ({"NODE_ID": node_id} if node_id else {})
    caplog.set_level(logging.INFO)

    assert run_node(env, adapter=adapter) == 1

    message = _sentinel_body(capsys.readouterr().out)["message"]
    assert message.startswith(f"{error_class}: ")
    errors = _harness_errors(caplog)
    assert len(errors) == 1 and message in errors[0].getMessage()


def test_the_harness_refuses_a_folder_with_an_old_file(harness_repo, capsys, caplog):
    """A file that is not `<table>.odcs.yaml` stops the run, even beside a valid contract."""
    old_file = harness_repo / "contracts" / "t.yml"
    old_file.write_text("nodes: []\n")
    adapter = FakeWarehouseAdapter({"select id from analytics.a": pa.table({"id": [1]})})
    caplog.set_level(logging.INFO)

    assert run_node(_env(harness_repo), adapter=adapter) == 1

    refusal = (
        f"{old_file}: runtime 0.13.0 reads only ODCS contracts named <table>.odcs.yaml; "
        "convert this file (https://github.com/carolsimone/continuo-python-runtime/blob/main/"
        "docs/boundary-contract.md#converting-a-contract-file)"
    )
    assert _sentinel_body(capsys.readouterr().out)["message"] == f"ContractError: {refusal}"
    errors = _harness_errors(caplog)
    assert len(errors) == 1 and refusal in errors[0].getMessage()
    assert adapter.ensured is None and adapter.loaded is None


def _api_repo(tmp_path, script_body):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "fx.py").write_text(script_body)
    write_contract(
        tmp_path / "contracts",
        schema="analytics", table="fx", owner="m", schedule="daily", criticality="SECONDARY",
        kind="python-api", script="scripts/fx.py", secret_ref="continuo-api-fx",
        output_columns=[{"name": "rate", "type": "DOUBLE PRECISION"}],
    )
    return tmp_path


def _api_env(repo):
    return {
        "NODE_ID": "analytics.fx", "TABLE_NAME": "fx", "TARGET_SCHEMA": "analytics",
        "CONTRACT_DIR": str(repo / "contracts"), "APP_ROOT": str(repo),
    }


def _sentinel_body(out):
    return json.loads(out.split("BEGIN===\n")[1].split("\n===CONTINUO")[0])


def test_python_api_node_runs_its_script_and_loads_the_result(tmp_path, capsys):
    repo = _api_repo(
        tmp_path,
        "import pyarrow as pa\n\ndef run(ctx):\n    return pa.table({'rate': [1.08]})\n",
    )
    adapter = FakeWarehouseAdapter()
    assert run_node(_api_env(repo), adapter=adapter) == 0
    assert adapter.loaded[2].column("rate").to_pylist() == [1.08]
    assert _sentinel_body(capsys.readouterr().out)["status"] == "success"


def test_python_api_ctx_read_is_a_read_error(tmp_path, capsys):
    repo = _api_repo(tmp_path, "def run(ctx):\n    return ctx.read('anything')\n")
    assert run_node(_api_env(repo), adapter=FakeWarehouseAdapter()) == 1
    assert "ReadError" in capsys.readouterr().out


def test_python_api_missing_env_key_is_a_script_error_naming_the_key(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("FX_API_KEY", raising=False)
    repo = _api_repo(tmp_path, "import os\n\ndef run(ctx):\n    return os.environ['FX_API_KEY']\n")
    assert run_node(_api_env(repo), adapter=FakeWarehouseAdapter()) == 1
    out = capsys.readouterr().out
    assert "ScriptError" in out and "FX_API_KEY" in out
