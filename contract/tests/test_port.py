"""Discovery tests for the WarehouseAdapter port.

These install REAL adapter packages (with genuine ``continuo_engine.adapters``
entry points) into throwaway virtualenvs and run ``discover_adapter`` against the
real ``importlib.metadata`` machinery — no monkeypatching of ``entry_points``, so the
tests exercise actual entry-point loading rather than an assumed return shape.
"""
import dataclasses
import subprocess
import textwrap

from pathlib import Path

import pyarrow as pa
import pytest

from continuo_engine_contract.keys import DuplicateKeyError
from continuo_engine_contract.port import (
    ENTRY_POINT_GROUP,
    COMPLETENESS,
    DEPENDENT_KINDS,
    DROP_SEMANTICS,
    AppendCapable,
    DependentsIntrospection,
    LiveColumn,
    TableIntrospection,
    TypeComparison,
    UpsertCapable,
    WarehouseAdapter,
)
from continuo_engine_contract.sizes import Fit

CONTRACT_ROOT = Path(__file__).resolve().parent.parent  # contract/


def test_warehouse_adapter_cannot_be_instantiated():
    """The port is abstract — a concrete adapter must implement every method."""
    with pytest.raises(TypeError):
        WarehouseAdapter()  # type: ignore[abstract]


def test_warehouse_adapter_requires_drop_schema():
    """drop_schema is part of the contract: omitting it blocks instantiation.

    A concrete adapter that implements every method except the teardown one must
    still be abstract, so the executor can rely on drop_schema existing on every
    installed engine.
    """

    class MissingDrop(WarehouseAdapter):
        @classmethod
        def required_env(cls):
            return []

        @classmethod
        def from_env(cls):
            return cls()

        def ensure_schema(self, schema):
            ...

        def build_empty_from_sql(self, schema, table, compiled_sql):
            ...

        def build_empty_from_prod(self, candidate_schema, prod_schema, table):
            ...

        def build_empty_from_columns(self, schema, table, columns, config):
            ...

        def check_binds(self, sql):
            ...

        def fetch(self, sql):
            ...

        def ensure_table(self, schema, table, columns, *, config):
            ...

        def load(self, schema, table, data):
            ...

        def close(self):
            ...

    with pytest.raises(TypeError, match="drop_schema"):
        MissingDrop()  # type: ignore[abstract]


def test_warehouse_adapter_requires_columns_and_binds_methods():
    """A subclass missing the 0.4.0 methods cannot be instantiated.

    Adapters implementing only the 0.3.0 surface (required_env, from_env,
    ensure_schema, drop_schema, build_empty_from_sql, build_empty_from_prod,
    close) must still be abstract, so callers can rely on build_empty_from_columns
    and check_binds existing on every installed engine.
    """

    class Partial(WarehouseAdapter):
        @classmethod
        def required_env(cls):
            return []

        @classmethod
        def from_env(cls):
            return cls()

        def ensure_schema(self, schema):
            ...

        def drop_schema(self, schema):
            ...

        def build_empty_from_sql(self, schema, table, compiled_sql):
            ...

        def build_empty_from_prod(self, candidate_schema, prod_schema, table):
            ...

        def close(self):
            ...

    with pytest.raises(TypeError, match="build_empty_from_columns|check_binds"):
        Partial()  # type: ignore[abstract]


def test_partial_engine_cannot_be_instantiated():
    """A class implementing only the validation half must fail at construction.

    One port means one class per engine covering both roles: an adapter that
    still only speaks validation DDL is abstract, so a half-migrated engine
    package cannot be constructed and silently fail later, at the first
    python-node read.
    """

    class HalfEngine(WarehouseAdapter):
        @classmethod
        def required_env(cls):
            return []

        @classmethod
        def from_env(cls):
            return cls()

        def ensure_schema(self, schema):
            ...

        def drop_schema(self, schema):
            ...

        def build_empty_from_sql(self, schema, table, compiled_sql):
            ...

        def build_empty_from_columns(self, schema, table, columns, config):
            ...

        def build_empty_from_prod(self, schema, prod_schema, table):
            ...

        def check_binds(self, sql):
            ...

        def close(self):
            ...

        # fetch / ensure_table / load deliberately missing

    with pytest.raises(TypeError):
        HalfEngine()  # type: ignore[abstract]


def test_single_entry_point_group_and_single_discovery():
    """One port, one entry-point group, one discovery function — no second half left."""
    from continuo_engine_contract import port

    assert port.ENTRY_POINT_GROUP == "continuo_engine.adapters"
    public = {name for name in dir(port) if not name.startswith("_")}
    # Asserted as exhaustive sets rather than as absent legacy spellings: the
    # merge left exactly one entry-point group, one discovery function, and
    # one port class, so a second of any of them fails here whatever it is
    # called. (tests/test_no_legacy_names.py owns the old spellings.)
    assert {n for n in public if n.endswith("ENTRY_POINT_GROUP")} == {"ENTRY_POINT_GROUP"}
    assert {n for n in public if n.startswith("discover")} == {"discover_adapter"}
    assert {n for n in public if n.endswith("Adapter")} == {"WarehouseAdapter"}


def test_ensure_table_signature_declares_config_keyword_only():
    """The port itself declares the physical-layout config parameter.

    Adapters receive the node's config through the abstract signature — they
    must never have to extend beyond the ABC to accept it. It is required and
    keyword-only: the harness passes ``config=`` unconditionally, and a
    positional-friendly signature would let callers regress to positional
    passing unnoticed.
    """
    import inspect

    sig = inspect.signature(WarehouseAdapter.ensure_table)
    params = list(sig.parameters)
    assert params == ["self", "schema", "table", "columns", "config", "primary_key"]
    config = sig.parameters["config"]
    assert config.kind is inspect.Parameter.KEYWORD_ONLY
    assert config.default is inspect.Parameter.empty


def test_ensure_table_accepts_an_optional_keyword_only_primary_key():
    """The harness passes primary_key only for upsert nodes, so it must default to ()."""
    import inspect

    primary_key = inspect.signature(WarehouseAdapter.ensure_table).parameters["primary_key"]
    assert primary_key.kind is inspect.Parameter.KEYWORD_ONLY
    assert primary_key.default == ()


def test_capabilities_declare_exactly_their_own_abstract_methods():
    """No capability ships a method that exists but raises 'unsupported'."""
    assert TableIntrospection.__abstractmethods__ == frozenset({"table_columns", "has_rows"})
    assert AppendCapable.__abstractmethods__ == frozenset({"table_columns", "has_rows", "append"})
    assert UpsertCapable.__abstractmethods__ == frozenset({"table_columns", "has_rows", "_upsert"})
    assert TypeComparison.__abstractmethods__ == frozenset({"table_columns", "has_rows", "query_columns"})


def test_a_partially_implemented_append_capability_cannot_be_instantiated():
    class NoIntrospection(AppendCapable):
        def append(self, schema, table, data):
            ...

    with pytest.raises(TypeError, match="table_columns"):
        NoIntrospection()  # type: ignore[abstract]


def test_a_partially_implemented_upsert_capability_cannot_be_instantiated():
    class NoEngineWrite(UpsertCapable):
        def table_columns(self, schema, table):
            return []

    with pytest.raises(TypeError, match="_upsert"):
        NoEngineWrite()  # type: ignore[abstract]


class _RecordingUpsert(UpsertCapable):
    def __init__(self):
        self.writes = []

    def table_columns(self, schema, table):
        return []

    def has_rows(self, schema, table):
        return False

    def _upsert(self, schema, table, data, primary_key):
        self.writes.append((schema, table, data, tuple(primary_key)))


def test_upsert_hands_unique_rows_to_the_engine_write():
    adapter = _RecordingUpsert()
    data = pa.table({"id": [1, 2], "v": ["a", "b"]})
    adapter.upsert("s", "t", data, ["id"])
    assert adapter.writes == [("s", "t", data, ("id",))]


def test_upsert_checks_the_key_before_the_engine_sees_any_row():
    adapter = _RecordingUpsert()
    with pytest.raises(DuplicateKeyError):
        adapter.upsert("s", "t", pa.table({"id": [1, 1]}), ["id"])
    assert adapter.writes == []


class _OwnTypeNames(TypeComparison):
    """An engine whose FLOAT has 8 bytes."""

    cast_cuts_text = False

    def table_columns(self, schema, table):
        return []

    def has_rows(self, schema, table):
        return False

    def query_columns(self, sql):
        return []

    def column_type(self, data_type):
        return super().column_type("double" if data_type == "FLOAT" else data_type)


def test_an_adapter_reads_the_shipped_engines_type_names_and_can_give_its_own():
    adapter = _OwnTypeNames()
    assert adapter.column_type("VARCHAR(50)").fit_in(adapter.column_type("VARCHAR(10)")) is Fit.TOO_LARGE
    assert adapter.column_type("DOUBLE").fit_in(adapter.column_type("FLOAT")) is Fit.FITS
    assert adapter.column_type("VARIANT") is None


def test_an_adapter_that_says_nothing_changes_no_type_in_place_and_knows_no_view():
    """No is always a safe answer: continuo then fills a new table."""
    assert _OwnTypeNames().changes_in_place("analytics", "orders", {"code": ("VARCHAR(2)", "VARCHAR(10)")}) == set()
    assert _OwnTypeNames().relation_kind("analytics", "orders") == "table"


class _ChangesAll(_OwnTypeNames):
    """An engine that makes each change it is asked about in place."""

    def _changes_in_place(self, old, new):
        return True


@pytest.mark.parametrize(("old", "new", "asked"), [
    ("VARCHAR(2)", "VARCHAR(10)", True),
    ("FLOAT", "DOUBLE", True),  # both have 8 bytes here
    ("VARCHAR(10)", "VARCHAR(2)", False),
    ("DECIMAL(12,2)", "DECIMAL(12,4)", False),
    ("INTEGER", "VARCHAR(20)", False),
    ("DATE", "TIMESTAMP", False),
])
def test_an_engine_is_only_asked_about_a_type_that_holds_every_value_of_the_old_one(old, new, asked):
    others = {"id": ("BIGINT", "INTEGER"), "code": ("VARCHAR(2)", "VARCHAR(10)")}
    in_place = _ChangesAll().changes_in_place("analytics", "orders", {**others, "c": (old, new)})
    assert in_place == ({"code", "c"} if asked else {"code"})


class _PortOnly(WarehouseAdapter):
    @classmethod
    def required_env(cls):
        return []

    @classmethod
    def from_env(cls):
        return cls()

    def ensure_schema(self, schema):
        ...

    def drop_schema(self, schema):
        ...

    def build_empty_from_sql(self, schema, table, compiled_sql):
        ...

    def build_empty_from_prod(self, candidate_schema, prod_schema, table):
        ...

    def build_empty_from_columns(self, schema, table, columns, config):
        ...

    def check_binds(self, sql):
        ...

    def fetch(self, sql):
        ...

    def ensure_table(self, schema, table, columns, *, config, primary_key=()):
        ...

    def load(self, schema, table, data):
        ...

    def close(self):
        ...


def test_capabilities_are_opt_in():
    adapter = _PortOnly()
    assert not isinstance(adapter, (TableIntrospection, AppendCapable, UpsertCapable, TypeComparison))


def test_live_column_is_a_frozen_value():
    assert LiveColumn("id", False, "bigint") == LiveColumn(name="id", nullable=False, data_type="bigint")
    with pytest.raises(dataclasses.FrozenInstanceError):
        LiveColumn("id", False, "bigint").name = "x"  # type: ignore[misc]


# --- Real installed-adapter discovery via throwaway venvs --------------------

_FIXTURE_MODULE = '''\
from continuo_engine_contract.port import WarehouseAdapter


class OneAdapter(WarehouseAdapter):
    @classmethod
    def required_env(cls):
        return []

    @classmethod
    def from_env(cls):
        return cls()

    def ensure_schema(self, schema):
        ...

    def drop_schema(self, schema):
        ...

    def build_empty_from_sql(self, schema, table, compiled_sql):
        ...

    def build_empty_from_prod(self, candidate_schema, prod_schema, table):
        ...

    def build_empty_from_columns(self, schema, table, columns, config):
        ...

    def check_binds(self, sql):
        ...

    def fetch(self, sql):
        ...

    def ensure_table(self, schema, table, columns, *, config):
        ...

    def load(self, schema, table, data):
        ...

    def close(self):
        ...


class TwoAdapter(OneAdapter):
    ...


not_an_adapter = object()
'''

_DISCOVER_SCRIPT = textwrap.dedent(
    """
    from continuo_engine_contract.port import discover_adapter, AdapterDiscoveryError
    try:
        name, cls = discover_adapter()
        print("OK", name, cls.__name__)
    except AdapterDiscoveryError as exc:
        print("ERR", exc)
    """
)


def _run_discovery(
    tmp_path: Path,
    entry_points: dict,
    module_body: str = _FIXTURE_MODULE,
    group: str = ENTRY_POINT_GROUP,
    script: str = _DISCOVER_SCRIPT,
) -> str:
    """Run discovery in a fresh venv holding the contract + a fixture adapter.

    Installs a generated fixture package declaring *entry_points* under *group*
    with *module_body* as its module source, then runs *script* (which calls
    ``discover_adapter``) and returns its stdout.
    """
    fixture = tmp_path / "fixture"
    (fixture / "cvfixtureadapters").mkdir(parents=True)
    (fixture / "cvfixtureadapters" / "__init__.py").write_text(module_body)
    eps = "\n".join(f'{name} = "cvfixtureadapters:{target}"' for name, target in entry_points.items())
    (fixture / "pyproject.toml").write_text(
        textwrap.dedent(
            f"""
            [project]
            name = "cvfixtureadapters"
            version = "0.0.0"
            requires-python = ">= 3.14"

            [project.entry-points."{group}"]
            {eps}

            [build-system]
            requires = ["hatchling"]
            build-backend = "hatchling.build"

            [tool.hatch.build.targets.wheel]
            packages = ["cvfixtureadapters"]
            """
        )
    )
    venv = tmp_path / "venv"
    subprocess.run(["uv", "venv", str(venv), "-p", "3.14"], check=True, capture_output=True)
    subprocess.run(
        ["uv", "pip", "install", "--python", str(venv), str(CONTRACT_ROOT), str(fixture)],
        check=True,
        capture_output=True,
    )
    py = venv / "bin" / "python"
    proc = subprocess.run([str(py), "-c", script], capture_output=True, text=True)
    return proc.stdout


def test_discover_adapter_raises_when_none_installed(tmp_path):
    """With no adapter package installed, discovery raises cleanly.

    This runs in a throwaway venv rather than the ambient one: the ambient
    environment in this workspace also has other, unrelated adapter packages
    installed alongside the contract, so it can never exercise the genuine
    zero-adapter path.
    """
    out = _run_discovery(tmp_path, {})
    assert out.startswith("ERR")
    assert "no engine adapter installed" in out


def test_discover_single_installed_adapter_is_found(tmp_path):
    """One installed adapter package → discovery returns its name and class."""
    out = _run_discovery(tmp_path, {"one": "OneAdapter"})
    assert out.strip() == "OK one OneAdapter"


def test_discover_multiple_installed_adapters_raises_naming_them(tmp_path):
    """Two installed adapters → discovery refuses and names both."""
    out = _run_discovery(tmp_path, {"one": "OneAdapter", "two": "TwoAdapter"})
    assert out.startswith("ERR")
    assert "one, two" in out


def test_discover_non_adapter_entry_point_raises(tmp_path):
    """An entry point that is not a WarehouseAdapter subclass is rejected."""
    out = _run_discovery(tmp_path, {"broken": "not_an_adapter"})
    assert out.startswith("ERR")
    assert "WarehouseAdapter subclass" in out


def test_discover_wraps_adapter_import_failure(tmp_path):
    """A failing adapter import surfaces as AdapterDiscoveryError, not a raw ImportError.

    That lets the runner still emit a structured result block for a malformed engine
    image rather than crashing with a traceback.
    """
    out = _run_discovery(
        tmp_path,
        {"one": "OneAdapter"},
        module_body="import definitely_missing_pkg_zzz  # noqa: F401\n",
    )
    assert out.startswith("ERR")
    assert "failed to load adapter entry point" in out


def test_the_dependents_capability_declares_exactly_its_own_abstract_method():
    assert DependentsIntrospection.__abstractmethods__ == frozenset({"dependents"})


def test_the_vocabularies_hold_the_documented_values():
    assert DROP_SEMANTICS == frozenset({"cascade", "late_binding"})
    assert COMPLETENESS == frozenset({"exact", "best_effort"})
    assert DEPENDENT_KINDS == frozenset({"view", "materialized_view", "table", "function", "procedure",
                                         "constraint", "policy", "rule", "other"})
