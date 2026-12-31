"""A ``replace`` node on postgres:16 ends every run with exactly the table its contract describes.

The runs go through the harness (``run_contract``) with a login that is no
superuser: it owns the node's schema and nothing else. What a person made by
hand belongs to another login, in a schema of their own. The shared conformance
class ``LoadConformance`` holds the cases that are the same on every engine.

Run the stack first:
    docker compose -f tests/smoke/postgres-stack/docker-compose.yml up -d --wait
"""
import contextlib
import logging
import os
import threading
import time
import uuid
from types import SimpleNamespace

import psycopg2
import pyarrow as pa
import pytest

from continuo_engine_contract.testing.conformance import CONTRACT_CHANGES, LoadConformance
from continuo_engine_contract.views import ViewDefinition
from continuo_postgres_adapter import swap
from continuo_postgres_adapter.adapter import PostgresAdapter

pytestmark = pytest.mark.integration

PG = dict(host="localhost", port=os.environ.get("VR_IT_PG_PORT", "15499"), dbname="warehouse")
ADMIN = dict(PG, user="continuo", password="continuo")

COLUMNS = [
    {"name": "id", "type": "BIGINT", "nullable": False},
    {"name": "region", "type": "VARCHAR(10)", "nullable": True},
    {"name": "amount", "type": "BIGINT", "nullable": True},
]
WITHOUT_REGION = [COLUMNS[0], COLUMNS[2]]
WITH_NOTE = [*COLUMNS, {"name": "note", "type": "VARCHAR(20)", "nullable": True}]


def _rows(*rows, names=("id", "region", "amount")):
    return pa.table({name: [row[i] for row in rows] for i, name in enumerate(names)})


FIRST = _rows((1, "north", 10), (2, "south", 20))
SECOND = _rows((3, "north", 30), (4, "south", 40))


class _Session:
    """One login's own connection, each statement its own transaction unless the test opens one.

    The server ends a statement or an open transaction after 15 s, so a test
    that fails while a load waits for its reader ends instead of hanging.
    """

    def __init__(self, user):
        limits = "-c statement_timeout=15s -c idle_in_transaction_session_timeout=15s"
        self.connection = psycopg2.connect(**dict(ADMIN, user=user, password=user, options=limits))
        self.connection.autocommit = True

    def __call__(self, statement):
        with self.connection.cursor() as cur:
            cur.execute(statement)
            return cur.fetchall() if cur.description else []


@pytest.fixture
def world():
    """A schema ``s`` of the login ``node``, a schema ``desk`` of the login ``person``, and a login ``reader``."""
    token = uuid.uuid4().hex[:8]
    names = SimpleNamespace(
        s=f"rep_{token}", desk=f"desk_{token}",
        node=f"node_{token}", person=f"person_{token}", reader=f"reader_{token}",
    )
    admin = _Session("continuo")
    logins = (names.node, names.person, names.reader)
    for login in logins:
        admin(f"CREATE ROLE {login} LOGIN PASSWORD '{login}' NOSUPERUSER")
    admin(f"CREATE SCHEMA {names.s} AUTHORIZATION {names.node}")
    admin(f"CREATE SCHEMA {names.desk} AUTHORIZATION {names.person}")
    admin(f"GRANT USAGE ON SCHEMA {names.s}, {names.desk} TO PUBLIC")
    names.admin = admin
    sessions = {login: _Session(login) for login in logins}
    names.as_node, names.as_person, names.as_reader = (sessions[login] for login in logins)
    names.adapter = PostgresAdapter(_Session(names.node).connection)
    yield names
    names.adapter.close()
    for session in sessions.values():
        session.connection.close()
    for login in logins:
        admin(f"DROP OWNED BY {login} CASCADE")
        admin(f"DROP ROLE {login}")
    admin.connection.close()


@pytest.fixture
def load(world, run_contract):
    """Run the ``replace`` node ``s.t`` with *data*; fails the test unless the run succeeds."""
    def run(data=SECOND, columns=COLUMNS, **options):
        code, message = run_contract(world.adapter, world.s, "t", columns, data, **options)
        assert code == 0, message

    return run


@pytest.fixture
def refused(world, run_contract):
    """Run the node ``s.t``, which must fail; returns the message and checks that the old rows are there."""
    def run(data=SECOND, columns=COLUMNS, **options):
        before = world.admin(f"SELECT 't'::text, t::text FROM {world.s}.t t ORDER BY 2")
        code, message = run_contract(world.adapter, world.s, "t", columns, data, **options)
        assert code == 1 and message.startswith("LoadError: failed to write"), message
        assert world.admin(f"SELECT 't'::text, t::text FROM {world.s}.t t ORDER BY 2") == before
        return message

    return run


def _deletions(caplog):
    """What the adapter logged as deleted, in alphabetical order."""
    return sorted(
        record.getMessage() for record in caplog.records
        if record.name == "continuo_postgres_adapter" and record.getMessage().startswith("deleted ")
    )


def _view(schema, name, sql):
    return ViewDefinition(schema, name, sql)


def _relations(world):
    """Every table, index, view and sequence of the node's schema."""
    rows = world.admin(
        "SELECT relname FROM pg_class WHERE relnamespace = "
        f"'{world.s}'::regnamespace AND relkind <> 't' ORDER BY 1"
    )
    return [name for (name,) in rows]


def _indexes(world, table):
    """Each index of ``s.table`` as its name and its definition after the table's name."""
    rows = world.admin(
        f"SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = '{world.s}' AND tablename = '{table}'"
    )
    return sorted((name, definition.split(" USING ")[1], "UNIQUE" in definition) for name, definition in rows)


def _acl(world, name):
    """Who may do what with ``s.name``, column rights included, and who owns it."""
    return world.admin(
        "SELECT pg_get_userbyid(relowner), (SELECT array_agg(a::text ORDER BY a::text) "
        "FROM unnest(COALESCE(relacl, acldefault('r', relowner))) a), relrowsecurity, relforcerowsecurity, reloptions::text, "
        "(SELECT array_agg(attname || attacl::text ORDER BY attnum) FROM pg_attribute "
        "WHERE attrelid = c.oid AND attacl IS NOT NULL) "
        f"FROM pg_class c WHERE oid = '{world.s}.{name}'::regclass"
    )


def _policies(world):
    return world.admin(
        "SELECT tablename, policyname, permissive, roles::text, cmd, qual, with_check FROM pg_policies "
        f"WHERE schemaname IN ('{world.s}', '{world.desk}') ORDER BY 1, 2"
    )


# --- the table the contract describes ---------------------------------------


@pytest.mark.parametrize("kind", ["python-node", "python-api", "python-csv"])
@pytest.mark.parametrize("change", CONTRACT_CHANGES.values(), ids=CONTRACT_CHANGES)
def test_a_run_after_a_contract_change_ends_with_the_table_of_the_contract(world, run_contract, change, kind):
    for columns, rows in ((change.before, change.old), (change.after, change.new)):
        data = pa.table(rows)
        code, message = run_contract(world.adapter, world.s, "t", columns, data, kind=kind)
        assert code == 0, message
        LoadConformance().expect_shape(world.adapter, world.s, "t", columns)
        names = [column["name"] for column in columns]
        # A csv file cannot tell a missing text from an empty one.
        missing = {c["name"]: "" if kind == "python-csv" and c["type"].startswith("VARCHAR") else None for c in columns}
        LoadConformance().expect_rows(
            world.adapter, world.s, "t", names,
            [tuple(missing[n] if row[n] is None else row[n] for n in names) for row in data.to_pylist()],
        )


def test_changed_indexes_under_the_same_names_are_those_of_the_contract(world, load):
    load(config={"indexes": [{"columns": ["region"], "name": "by_place"}, {"columns": ["id"]}]})
    config = {"indexes": [
        {"columns": ["amount", "id"], "name": "by_place"},
        {"columns": ["id"], "unique": True},
        {"columns": ["region"], "type": "hash"},
    ]}
    load(config=config)
    indexes = _indexes(world, "t")
    assert indexes == [
        ("by_place", "btree (amount, id)", False),
        ("ix_t_id", "btree (id)", True),
        ("ix_t_region", "hash (region)", False),
    ]
    # The release check builds its own empty table from the same contract, in its own schema.
    twin = f"{world.s}_twin"
    world.adapter.drop_schema(twin)
    world.admin(f"CREATE SCHEMA {twin} AUTHORIZATION {world.node}")
    world.adapter.build_empty_from_columns(twin, "t", COLUMNS, config)
    assert _indexes(SimpleNamespace(admin=world.admin, s=twin), "t") == indexes


def test_three_runs_leave_the_same_columns_indexes_rights_and_policies_and_nothing_else(world, load):
    config = {"indexes": [{"columns": ["region"]}, {"columns": ["id"], "unique": True, "name": "one_id"}]}
    load(config=config)
    s, reader, person = world.s, world.reader, world.person
    for statement in (
        f"GRANT SELECT, INSERT ON {s}.t TO {person} WITH GRANT OPTION",
        f"GRANT SELECT (id, region), UPDATE (amount) ON {s}.t TO {reader}",
        f"GRANT REFERENCES ON {s}.t TO PUBLIC",
        f"REVOKE TRUNCATE ON {s}.t FROM {world.node}",
        f"ALTER TABLE {s}.t ENABLE ROW LEVEL SECURITY",
        f"CREATE POLICY north ON {s}.t FOR SELECT TO {reader}, {person} USING (region = 'north' AND t.id > 0)",
        f"CREATE POLICY small ON {s}.t AS RESTRICTIVE FOR UPDATE USING (amount < 100) WITH CHECK (amount < 50)",
    ):
        world.as_node(statement)

    def state():
        return _relations(world), _indexes(world, "t"), _acl(world, "t"), _policies(world)

    before = state()
    assert before[0] == ["ix_t_region", "one_id", "t"] and len(before[3]) == 2
    for data in (FIRST, SECOND, SECOND):
        load(data, config=config)
        assert state() == before
    LoadConformance().expect_shape(world.adapter, s, "t", COLUMNS)


def test_a_table_name_longer_than_postgres_keeps_is_replaced_too(world, run_contract):
    table = "t" * 70
    for data in (FIRST, SECOND):
        code, message = run_contract(world.adapter, world.s, table, COLUMNS, data)
        assert code == 0, message
    assert _relations(world) == ["t" * 63]
    assert world.admin(f"SELECT sum(id) FROM {world.s}.{'t' * 63}") == [(7,)]


def test_an_append_table_keeps_its_rows_and_is_never_built_again(world, run_contract):
    def append(columns, data):
        return run_contract(world.adapter, world.s, "log", columns, data, mode_type="append")

    assert append(COLUMNS, FIRST)[0] == 0
    oid = world.admin(f"SELECT '{world.s}.log'::regclass::oid")
    assert append(COLUMNS, SECOND)[0] == 0
    code, message = append(WITH_NOTE, _rows((5, "x", 1, "n"), names=("id", "region", "amount", "note")))
    assert code == 1 and "missing column(s) ['note']" in message
    assert world.admin(f"SELECT '{world.s}.log'::regclass::oid") == oid
    assert world.admin(f"SELECT count(*) FROM {world.s}.log") == [(4,)]


# --- a run that stops -------------------------------------------------------


def _wait_until(condition, seconds=10):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "the condition never held"
        time.sleep(0.02)


def _wait_for_locks(world, count):
    """Return once *count* sessions of the login ``node`` wait for a lock."""
    _wait_until(lambda: world.admin(
        f"SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND usename = '{world.node}'"
    ) == [(count,)])


@pytest.fixture
def in_background():
    """Run a callable in a thread; the test gets the list its result (or error) is put in."""
    threads = []

    def start(work):
        results = []

        def body():
            try:
                results.append(work())
            except Exception as exc:
                results.append(exc)

        thread = threading.Thread(target=body)
        thread.start()
        threads.append(thread)
        return results, thread

    yield start
    for thread in threads:
        thread.join(20)


def test_a_run_killed_when_every_row_is_in_leaves_the_old_table_and_its_views(world, load, in_background):
    load(FIRST)
    world.as_node(f"CREATE VIEW {world.s}.v AS SELECT * FROM {world.s}.t")
    reading = world.as_person
    world.as_node(f"GRANT SELECT ON {world.s}.t TO {world.person}")
    reading("BEGIN")
    reading(f"SELECT * FROM {world.s}.t")  # keeps the old table: the load waits for it with all rows in
    victim = PostgresAdapter(_Session(world.node).connection)
    pid = victim.fetch("SELECT pg_backend_pid() AS pid").to_pylist()[0]["pid"]
    results, thread = in_background(lambda: victim.load(world.s, "t", SECOND, columns=COLUMNS, config={}))
    _wait_until(lambda: world.admin(
        f"SELECT count(*) FROM pg_stat_activity WHERE pid = {pid} AND wait_event_type = 'Lock'"
    ) == [(1,)])
    world.admin(f"SELECT pg_terminate_backend({pid})")
    thread.join(10)
    reading("COMMIT")
    assert isinstance(results[0], psycopg2.Error)
    assert world.as_node(f"SELECT id FROM {world.s}.v ORDER BY 1") == [(1,), (2,)]
    assert _relations(world) == ["t", "v"]
    load(SECOND, columns=COLUMNS, views=[_view(world.s, "v", f"SELECT * FROM {world.s}.t")])
    assert world.as_node(f"SELECT id FROM {world.s}.v ORDER BY 1") == [(3,), (4,)]
    assert _relations(world) == ["t", "v"]


def test_rows_an_index_refuses_leave_the_old_table(world, load, refused):
    config = {"indexes": [{"columns": ["id"], "unique": True}]}
    load(FIRST, config=config)
    message = refused(_rows((5, "north", 1), (5, "south", 2)), config=config)
    assert "Key (id)=(5) is duplicated" in message
    assert _relations(world) == ["ix_t_id", "t"]


def test_loads_of_one_table_at_once_all_succeed_the_first_ones_too(world, in_background):
    loaders = [PostgresAdapter(_Session(world.node).connection) for _ in range(6)]
    tables = [f"t{n}" for n in range(8)]
    together = threading.Barrier(len(loaders), timeout=20)

    def loader(adapter):
        for table in tables:
            together.wait()
            for _ in range(2):
                adapter.load(world.s, table, SECOND, columns=COLUMNS, config={"indexes": [{"columns": ["id"]}]})

    started = [in_background(lambda adapter=adapter: loader(adapter)) for adapter in loaders]
    for _, thread in started:
        thread.join(30)
    for adapter in loaders:
        adapter.close()
    assert [results for results, _ in started] == [[None]] * len(loaders)
    assert _relations(world) == sorted([*tables, *(f"ix_{table}_id" for table in tables)])
    assert world.admin(f"SELECT count(*) FROM {world.s}.t0") == [(2,)]


# --- owned views ------------------------------------------------------------


def test_the_callers_views_show_the_new_columns_and_keep_their_rights(world, load):
    s, reader = world.s, world.reader
    load(FIRST)
    owned = [
        _view(s, "on_view", f"SELECT * FROM {s}.on_table WHERE id > 0 -- every row"),
        _view(s, "on_table", f"SELECT * FROM {s}.t;"),
    ]
    world.as_node(f"CREATE VIEW {s}.on_table WITH (security_barrier = true) AS SELECT * FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.on_view AS SELECT * FROM {s}.on_table")
    world.as_node(f"GRANT SELECT ON {s}.on_view TO {reader}")
    world.as_node(f"GRANT SELECT (id) ON {s}.on_table TO {reader}")
    before = [_acl(world, name) for name in ("on_table", "on_view")]
    data = _rows((7, "north", 70, "new"), names=("id", "region", "amount", "note"))
    for _ in range(2):
        load(data, columns=WITH_NOTE, views=owned)
        assert world.as_reader(f"SELECT note, id FROM {s}.on_view") == [("new", 7)]
        assert world.as_reader(f"SELECT id FROM {s}.on_table") == [(7,)]
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            world.as_reader(f"SELECT note FROM {s}.on_table")
        assert [_acl(world, name) for name in ("on_table", "on_view")] == before


def test_default_privileges_do_not_widen_the_rights_of_the_new_table_or_view(world, load):
    s, reader = world.s, world.reader
    load(FIRST)
    world.as_node(f"CREATE VIEW {s}.v AS SELECT * FROM {s}.t")
    world.as_node(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {s} GRANT SELECT ON TABLES TO {reader}")
    before = [_acl(world, name) for name in ("t", "v")]
    load(views=[_view(s, "v", f"SELECT * FROM {s}.t")])
    assert [_acl(world, name) for name in ("t", "v")] == before
    for name in ("t", "v"):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            world.as_reader(f"SELECT * FROM {s}.{name}")


def test_a_table_of_another_owner_keeps_that_owner(world, load):
    """The login is a member of the role that owns the table, which is enough to replace it."""
    load(FIRST)
    world.admin(f"GRANT {world.person} TO {world.node}")
    world.admin(f"GRANT CREATE ON SCHEMA {world.s} TO {world.person}")
    world.admin(f"ALTER TABLE {world.s}.t OWNER TO {world.person}")
    load(SECOND)
    assert _acl(world, "t")[0][0] == world.person


# --- rights and policies that decide who reads which rows -------------------


def test_a_login_that_may_read_some_rows_still_reads_only_those(world, load):
    s, desk, reader = world.s, world.desk, world.reader
    load(FIRST)
    world.as_person(f"CREATE TABLE {desk}.allowed (login text, region text)")
    world.as_person(f"INSERT INTO {desk}.allowed VALUES ('{reader}', 'south')")
    world.as_person(f"GRANT SELECT ON {desk}.allowed TO {reader}, {world.node}")
    world.as_node(f"GRANT SELECT ON {s}.t TO {reader}")
    world.as_node(f"ALTER TABLE {s}.t ENABLE ROW LEVEL SECURITY")
    world.as_node(
        f"CREATE POLICY own_region ON {s}.t FOR SELECT TO {reader} USING "
        f"(EXISTS (SELECT 1 FROM {desk}.allowed a WHERE a.login = CURRENT_USER AND a.region = t.region))"
    )
    assert world.as_reader(f"SELECT id FROM {s}.t") == [(2,)]
    load(SECOND)
    assert world.as_reader(f"SELECT id FROM {s}.t") == [(4,)]


@pytest.mark.parametrize("on_the_path", [False, True])
def test_a_policy_of_another_table_that_reads_this_one_is_there_after_the_load(world, load, caplog, on_the_path):
    """Postgres shows a table the search path finds without its schema, in a policy too."""
    s, reader = world.s, world.reader
    if on_the_path:
        world.adapter.fetch(f"SELECT set_config('search_path', '{s}', false)")
    load(FIRST)
    world.as_node(f"CREATE TABLE {s}.orders (id bigint, amount bigint)")
    world.as_node(f"INSERT INTO {s}.orders VALUES (1, 5), (3, 7)")
    world.as_node(f"GRANT SELECT ON {s}.orders, {s}.t TO {reader}")
    world.as_node(f"ALTER TABLE {s}.orders ENABLE ROW LEVEL SECURITY")
    world.as_node(f"CREATE VIEW {s}.ids AS SELECT id FROM {s}.t")
    world.as_node(f"GRANT SELECT ON {s}.ids TO {reader}")
    world.as_node(f"CREATE POLICY known ON {s}.orders USING (id IN (SELECT id FROM {s}.t))")
    world.as_node(f"CREATE POLICY seen ON {s}.orders AS RESTRICTIVE USING (id IN (SELECT id FROM {s}.ids))")
    before = _policies(world)
    assert world.as_reader(f"SELECT id FROM {s}.orders") == [(1,)]
    with caplog.at_level(logging.WARNING):
        load(SECOND, views=[_view(s, "ids", f"SELECT id FROM {s}.t")])
    assert _policies(world) == before
    assert world.as_reader(f"SELECT id FROM {s}.orders") == [(3,)]
    assert _deletions(caplog) == []


def test_a_policy_on_a_removed_column_fails_the_run_and_keeps_the_old_table(world, load, refused):
    load(FIRST)
    world.as_node(f"ALTER TABLE {world.s}.t ENABLE ROW LEVEL SECURITY")
    world.as_node(f"CREATE POLICY north_only ON {world.s}.t USING (region = 'north')")
    before = _policies(world), _acl(world, "t")
    message = refused(_rows((9, 90), names=("id", "amount")), columns=WITHOUT_REGION)
    assert "policy north_only" in message and 'column "region" does not exist' in message
    assert "the old table stays" in message
    assert (_policies(world), _acl(world, "t")) == before


def test_a_right_on_a_removed_column_fails_the_run_and_keeps_the_old_table(world, load, refused):
    load(FIRST)
    world.as_node(f"GRANT SELECT (id, region) ON {world.s}.t TO {world.reader}")
    message = refused(_rows((9, 90), names=("id", "amount")), columns=WITHOUT_REGION)
    assert f"SELECT on column region for {world.reader}" in message and "the old table stays" in message
    assert world.as_reader(f"SELECT id, region FROM {world.s}.t") == [(1, "north"), (2, "south")]


# --- what a person made by hand ---------------------------------------------


def test_objects_made_by_hand_are_deleted_and_the_log_names_each(world, load, caplog):
    s, desk, person = world.s, world.desk, world.person
    load(FIRST)
    owned = _view(s, "totals", f"SELECT region, sum(amount) AS amount FROM {s}.t GROUP BY region")
    world.as_node(f"CREATE VIEW {s}.totals AS {owned.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.totals TO {person}, {world.reader}")
    world.as_person(f"CREATE VIEW {desk}.my_view AS SELECT id FROM {s}.t")
    world.as_person(f"CREATE MATERIALIZED VIEW {desk}.my_copy AS SELECT id FROM {s}.t")
    world.as_person(f"CREATE VIEW {desk}.my_totals AS SELECT amount FROM {s}.totals")
    world.as_person(f"CREATE VIEW {desk}.my_own AS SELECT 1 AS one")
    world.as_node(f"CREATE INDEX by_hand ON {s}.t (amount)")
    with caplog.at_level(logging.WARNING, logger="continuo_postgres_adapter"):
        load(SECOND, views=[owned])
    assert world.as_reader(f"SELECT sum(amount) FROM {s}.totals") == [(70,)]
    left = world.admin(f"SELECT relname FROM pg_class WHERE relnamespace = '{desk}'::regnamespace AND relkind IN ('v', 'm')")
    assert left == [("my_own",)]
    assert _deletions(caplog) == sorted(
        f"deleted {what}, and did not create it again: a load of {s}.t builds a new table" for what in (
            f"materialized view {desk}.my_copy (owner {person})",
            f"view {desk}.my_totals (owner {person})",
            f"view {desk}.my_view (owner {person})",
            f"index {s}.by_hand (owner {world.node})",
        )
    )


def test_a_table_that_only_loses_a_column_is_not_logged_as_deleted(world, load, caplog):
    """A column of the table's row type goes with the table; the table it is in stays, a child table does not."""
    s, desk, person = world.s, world.desk, world.person
    load(FIRST)
    world.as_node(f"CREATE TABLE {s}.child () INHERITS ({s}.t)")
    world.as_person(f'CREATE TABLE {desk}.notes (id bigint, "The row" {s}.t, "all" {s}.t[])')
    world.as_person(f"INSERT INTO {desk}.notes (id) VALUES (7)")
    world.as_person(f"CREATE TYPE {desk}.pair AS (n int, line {s}.t)")
    with caplog.at_level(logging.WARNING, logger="continuo_postgres_adapter"):
        load(SECOND)
    assert world.as_person(f"SELECT * FROM {desk}.notes") == [(7,)]
    assert world.admin(f"SELECT to_regclass('{s}.child')") == [(None,)]
    assert _deletions(caplog) == sorted(
        f"deleted {what}, and did not create it again: a load of {s}.t builds a new table" for what in (
            f"table {s}.child (owner {world.node})",
            f"column The row of table {desk}.notes (owner {person})",
            f"column all of table {desk}.notes (owner {person})",
            f"column line of composite type {desk}.pair (owner {person})",
        )
    )


def test_what_a_person_added_to_the_table_or_an_owned_view_is_logged_when_it_goes(world, load, caplog):
    s, node = world.s, world.node
    load(FIRST)
    view = _view(s, "v", f"SELECT id, amount FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node(f"CREATE TABLE {s}.regions (name varchar(10) PRIMARY KEY)")
    world.as_node(f"INSERT INTO {s}.regions VALUES ('north'), ('south')")
    world.as_node(f"CREATE TABLE {s}.parent (id bigint NOT NULL, region varchar(10), amount bigint)")
    world.as_node(f"ALTER TABLE {s}.t INHERIT {s}.parent")
    world.as_node(f"ALTER TABLE {s}.t ADD CONSTRAINT positive CHECK (amount > 0)")
    world.as_node(f"ALTER TABLE {s}.t ADD CONSTRAINT known FOREIGN KEY (region) REFERENCES {s}.regions")
    world.as_node(f"ALTER TABLE {s}.t ADD CONSTRAINT one_id UNIQUE (id)")
    world.as_node(f"ALTER TABLE {s}.t ALTER COLUMN amount SET DEFAULT 1")
    world.as_node(f"CREATE STATISTICS {s}.id_amount ON id, amount FROM {s}.t")
    world.as_node(f"CREATE RULE keep AS ON DELETE TO {s}.t DO INSTEAD NOTHING")
    world.as_node(f"CREATE FUNCTION {s}.noop() RETURNS trigger LANGUAGE plpgsql AS 'BEGIN RETURN NULL; END'")
    world.as_node(f"CREATE TRIGGER audit AFTER INSERT ON {s}.t EXECUTE FUNCTION {s}.noop()")
    world.as_node(f"CREATE TRIGGER write_v INSTEAD OF INSERT ON {s}.v FOR EACH ROW EXECUTE FUNCTION {s}.noop()")
    world.admin(f"CREATE PUBLICATION pub_{s} FOR TABLE {s}.t")
    try:
        with caplog.at_level(logging.WARNING, logger="continuo_postgres_adapter"):
            load(SECOND, views=[view])
    finally:
        world.admin(f"DROP PUBLICATION pub_{s}")
    assert _deletions(caplog) == sorted(
        f"deleted {what}, and did not create it again: a load of {s}.t builds a new table" for what in (
            f"table constraint positive on {s}.t (owner {node})",
            f"table constraint known on {s}.t (owner {node})",
            f"table constraint one_id on {s}.t (owner {node})",
            f"default value for {s}.t.amount (owner {node})",
            f"statistics object {s}.id_amount (owner {node})",
            f"rule keep on {s}.t (owner {node})",
            f"trigger audit on {s}.t (owner {node})",
            f"trigger write_v on {s}.v (owner {node})",
            f"publication relation {s}.t in publication pub_{s} (owner continuo)",
            f"membership of {s}.t in the table {s}.parent (owner {node})",
        )
    )


def test_an_index_name_another_table_has_fails_the_run_by_name(world, load, refused):
    config = {"indexes": [{"name": "ix_shared", "columns": ["id"]}]}
    load(FIRST)
    world.adapter.load(world.s, "other", FIRST, columns=COLUMNS, config=config)
    message = refused(config=config)
    assert f"the index ix_shared of {world.s}.t" in message and "already exists" in message


def test_a_failed_run_deletes_and_logs_nothing(world, load, refused, caplog):
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {world.s}.t TO {world.person}")
    world.as_person(f"CREATE VIEW {world.desk}.my_view AS SELECT id FROM {world.s}.t")
    world.as_node(f"CREATE VIEW {world.s}.v AS SELECT region FROM {world.s}.t")
    with caplog.at_level(logging.WARNING, logger="continuo_postgres_adapter"):
        message = refused(
            _rows((9, 90), names=("id", "amount")), columns=WITHOUT_REGION,
            views=[_view(world.s, "v", f"SELECT region FROM {world.s}.t")],
        )
    assert f"view {world.s}.v" in message and 'column "region" does not exist' in message
    assert world.as_person(f"SELECT id FROM {world.desk}.my_view ORDER BY 1") == [(1,), (2,)]
    assert _deletions(caplog) == []


def test_a_view_that_holds_the_name_of_the_table_is_not_replaced(world, run_contract):
    world.as_node(f"CREATE VIEW {world.s}.t AS SELECT 1 AS id")
    code, message = run_contract(world.adapter, world.s, "t", COLUMNS, FIRST)
    assert code == 1 and f"{world.s}.t is a view, not a table" in message
    assert world.as_node(f"SELECT id FROM {world.s}.t") == [(1,)]


# --- readers while a load runs ----------------------------------------------


def test_a_reader_sees_the_whole_old_table_or_the_whole_new_one(world, load):
    """Each load writes its own number into every row, so a mixed or partial read shows."""
    s, size = world.s, 3000

    def data(run):
        return _rows(*[(i, "north", run) for i in range(size)])

    views = [_view(s, "v", f"SELECT * FROM {s}.t"), _view(s, "w", f"SELECT * FROM {s}.v")]
    load(data(0))
    for view in views:
        world.as_node(f"CREATE VIEW {s}.{view.name} AS {view.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.v, {s}.w TO {world.reader}")
    stop, seen, errors = threading.Event(), {name: [] for name in "tvw"}, []

    def read(name):
        session = _Session(world.reader)
        try:
            while not stop.is_set():
                seen[name] += session(f"SELECT count(*), min(amount), max(amount) FROM {s}.{name}")
        except Exception as exc:
            errors.append((name, exc))
        finally:
            session.connection.close()

    readers = [threading.Thread(target=read, args=(name,)) for name in seen]
    for thread in readers:
        thread.start()
    try:
        for run in range(1, 16):
            load(data(run), config={"indexes": [{"columns": ["id"]}]}, views=views)
    finally:
        stop.set()
        for thread in readers:
            thread.join(10)
    assert errors == []
    for reads in seen.values():
        assert {(count, low == high) for count, low, high in reads} == {(size, True)}
        assert len({low for _, low, _ in reads}) > 3  # it read while the loads ran
        assert [low for _, low, _ in reads] == sorted(low for _, low, _ in reads)


@pytest.fixture
def waiting_load(world, load, in_background):
    """Start a load while a transaction of ``person`` has read a relation; returns once the load waits for a lock."""
    def start(relation, **options):
        world.as_person("BEGIN")
        world.as_person(f"SELECT * FROM {relation}")
        results, loading = in_background(lambda: load(**options))
        _wait_for_locks(world, 1)
        return results, loading

    return start


def test_a_reader_that_holds_the_table_and_then_reads_an_owned_view_gets_its_rows(world, load, waiting_load, caplog):
    """A load that waits for the table while it holds the view would end the reader with a deadlock.

    It lets go of the view once, then waits for the table alone.
    """
    s = world.s
    load(FIRST)
    view = _view(s, "v", f"SELECT id FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.v TO {world.person}")
    caplog.set_level(logging.WARNING, logger="continuo_postgres_adapter")
    results, loading = waiting_load(f"{s}.t", views=[view])
    time.sleep(1.3)  # longer than deadlock_timeout: the reader, not the load, would be the one that ends
    assert world.as_person(f"SELECT id FROM {s}.v ORDER BY 1") == [(1,), (2,)]
    world.as_person("COMMIT")
    loading.join(20)
    assert results == [None]
    assert world.as_person(f"SELECT id FROM {s}.v ORDER BY 1") == [(3,), (4,)]
    waits = [record.getMessage() for record in caplog.records if "waits (attempt" in record.getMessage()]
    assert waits == [f"another session uses {s}.t, so the swap of the new table {s}.t waits (attempt 1)"]


def test_a_reader_that_holds_a_copy_and_then_reads_the_table_gets_its_rows(world, load, in_background, caplog):
    """The drop needs both the other way round, and the copy belongs to a person. The rows are loaded once."""
    s, desk = world.s, world.desk
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    world.as_person(f"CREATE MATERIALIZED VIEW {desk}.my_copy AS SELECT id FROM {s}.t")
    caplog.set_level(logging.INFO, logger="continuo_postgres_adapter")
    world.as_person("BEGIN")
    world.as_person(f"SELECT * FROM {desk}.my_copy")
    results, loading = in_background(load)
    # The load asks for the copy's lock for a few milliseconds at a time, too short to be seen for sure.
    _wait_until(lambda: "waits (attempt" in caplog.text)
    time.sleep(1.3)  # longer than deadlock_timeout, as above
    assert world.as_person(f"SELECT id FROM {s}.t ORDER BY 1") == [(1,), (2,)]
    world.as_person("COMMIT")
    loading.join(20)
    assert results == [None]
    assert world.as_node(f"SELECT id FROM {s}.t ORDER BY 1") == [(3,), (4,)]
    assert sum("row(s) into a new table" in record.getMessage() for record in caplog.records) == 1


def test_a_reader_of_an_owned_view_that_queues_behind_a_waiting_load_gets_its_rows(world, load, waiting_load, in_background):
    """It has the view and waits for the table for almost deadlock_timeout when the load gets the table."""
    s = world.s
    load(FIRST)
    view = _view(s, "v", f"SELECT id FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.v TO {world.person}, {world.reader}")
    results, loading = waiting_load(f"{s}.t", views=[view])
    time.sleep(1)  # the load waits for the table and holds nothing by now
    rows, reading = in_background(lambda: world.as_reader(f"SELECT id, pg_sleep(0.3)::text FROM {s}.v ORDER BY 1"))
    time.sleep(0.92)
    world.as_person("COMMIT")
    reading.join(20)
    loading.join(20)
    assert ([[row[0] for row in read] if isinstance(read, list) else read for read in rows], results) == ([[1, 2]], [None])


def test_a_reader_that_holds_the_table_and_queues_for_an_owned_view_behind_the_load_gets_its_rows(
    world, load, waiting_load, in_background
):
    """It has waited for the view for most of deadlock_timeout when the load gets the view and wants the table."""
    s = world.s
    load(FIRST)
    view = _view(s, "v", f"SELECT id FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.v TO {world.person}, {world.reader}")
    world.as_reader("BEGIN")
    world.as_reader(f"SELECT * FROM {s}.t")
    results, loading = waiting_load(f"{s}.v", views=[view])
    rows, reading = in_background(lambda: world.as_reader(f"SELECT id FROM {s}.v ORDER BY 1"))
    time.sleep(0.6)
    world.as_person("COMMIT")
    reading.join(20)
    world.as_reader("COMMIT")
    loading.join(20)
    assert (rows, results) == ([[(1,), (2,)]], [None])


@pytest.mark.parametrize("by_hand", [
    "MATERIALIZED VIEW {desk}.notes AS SELECT id FROM {s}.t",
    "TABLE {desk}.notes (id bigint REFERENCES {s}.t (id))",
], ids=["a copy", "a table with a foreign key"])
def test_a_reader_of_what_the_drop_locks_that_queues_for_an_owned_view_gets_its_rows(
    world, load, in_background, monkeypatch, by_hand
):
    """It has waited for the view for most of deadlock_timeout when the drop wants what it holds."""
    s, desk = world.s, world.desk
    layout = {"indexes": [{"columns": ["id"], "unique": True}]}
    load(FIRST, config=layout)
    view = _view(s, "v", f"SELECT id FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.v TO {world.person}")
    world.as_node(f"GRANT REFERENCES ON {s}.t TO {world.person}")
    world.as_person("CREATE " + by_hand.format(s=s, desk=desk))
    world.as_person("BEGIN")
    world.as_person(f"SELECT * FROM {desk}.notes")
    reads, read_the_parts = [], swap._parts_deleted

    def and_then_a_read(*args):
        parts = read_the_parts(*args)
        if not reads:
            reads.append(in_background(lambda: world.as_person(f"SELECT id FROM {s}.v ORDER BY 1")))
            time.sleep(0.6)
        return parts

    monkeypatch.setattr(swap, "_parts_deleted", and_then_a_read)
    monkeypatch.setattr(swap, "_DROP_SHARE", 0.8)  # so the reader's deadlock_timeout surely ends during the drop
    results, loading = in_background(lambda: load(views=[view], config=layout))
    _wait_until(lambda: reads and reads[0][0])
    world.as_person("COMMIT")
    loading.join(20)
    assert (reads[0][0], results) == ([[(1,), (2,)]], [None])


def test_a_session_that_grants_a_right_and_then_reads_the_table_gets_its_rows(
    world, load, waiting_load, in_background
):
    """It has not committed the right, and has waited for the table for most of deadlock_timeout when the load gets it."""
    s, reader = world.s, world.reader
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    results, loading = waiting_load(f"{s}.t")
    time.sleep(1)
    world.as_node("BEGIN")
    world.as_node(f"GRANT SELECT ON {s}.t TO {reader}")
    rows, reading = in_background(lambda: world.as_node(f"SELECT id FROM {s}.t ORDER BY 1"))
    time.sleep(0.6)
    world.as_person("COMMIT")
    reading.join(20)
    world.as_node("COMMIT")
    loading.join(20)
    assert (rows, results) == ([[(1,), (2,)]], [None])
    assert world.admin(f"SELECT has_table_privilege('{reader}', '{s}.t', 'SELECT')") == [(True,)]


@contextlib.contextmanager
def _readers_that_never_pause(login, queries, start_every):
    """One session of *login* for each query, which sends it again and again; yields the reads and the errors."""
    stop, reads, errors = threading.Event(), [], []

    def read(query):
        session = _Session(login)
        try:
            while not stop.is_set():
                reads.append(session(query)[0][0])
        except Exception as exc:
            errors.append(exc)
        finally:
            session.connection.close()

    readers = [threading.Thread(target=read, args=(query,)) for query in queries]
    try:
        for thread in readers:
            thread.start()
            time.sleep(start_every)
        yield reads, errors
    finally:
        stop.set()
        for thread in readers:
            thread.join(20)


@pytest.mark.parametrize("query,relations,patience,spared", [
    ("SELECT count(*), pg_sleep(0.5)::text FROM {}", ["t", "t", "t", "v", "v", "v"], None, True),
    ("SELECT count(*), pg_sleep(1.5)::text FROM {}", ["t", "t", "t"], None, True),
    ("SELECT count(*), pg_sleep(1.5)::text FROM {}", ["t", "t", "t", "v", "v", "v"], 1, True),
    ("SELECT count(*), pg_sleep(0.2)::text FROM {0} JOIN {1} USING (id)", ["v t", "t v", "v t", "t v"], 1, False),
], ids=["one relation each", "long queries of the table", "long queries of each", "both in either order"])
def test_a_load_gets_its_turn_among_readers_that_never_pause(
    world, load, in_background, monkeypatch, query, relations, patience, spared
):
    """No reader of one relation gets an error. When some lock both in the other order, one always waits for the load.

    A long query runs for longer than a load waits while it holds a lock. The
    login's lock_timeout is for one wait, not for all of them.
    """
    if patience:
        monkeypatch.setattr(swap, "_PATIENCE", patience)
        monkeypatch.setattr(swap, "_PATIENT_TRIES", 2)
    s = world.s
    load(FIRST)
    view = _view(s, "v", f"SELECT id FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.v TO {world.reader}")
    world.adapter.fetch("SELECT set_config('lock_timeout', '4s', false)")
    queries = [query.format(*(f"{s}.{name}" for name in names.split())) for names in relations]
    with _readers_that_never_pause(world.reader, queries, start_every=1.5 / len(queries)) as (reads, errors):
        results, loading = in_background(lambda: load(SECOND, views=[view]))
        loading.join(12)
        in_time = list(results)
    assert in_time == [None] and set(reads) == {2}
    assert [error for error in errors if spared or not isinstance(error, psycopg2.errors.DeadlockDetected)] == []


def test_a_load_gets_its_turn_among_readers_of_a_copy_that_never_pause(world, load, in_background, monkeypatch):
    """Each reads a person's copy for longer than a patient load waits, and one always reads."""
    monkeypatch.setattr(swap, "_PATIENCE", 0.5)
    monkeypatch.setattr(swap, "_PATIENT_TRIES", 2)
    s, desk = world.s, world.desk
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    world.as_person(f"CREATE MATERIALIZED VIEW {desk}.my_copy AS SELECT id FROM {s}.t")
    query = f"SELECT count(*), pg_sleep(1.5) FROM {desk}.my_copy"
    with _readers_that_never_pause(world.person, [query] * 3, start_every=0.5) as (_, errors):
        results, loading = in_background(load)
        loading.join(12)
        in_time = list(results)
    assert in_time == [None]
    assert {type(error) for error in errors} == {psycopg2.errors.UndefinedTable}  # the load deleted the copy


def test_loads_of_two_tables_below_one_owned_view_both_succeed(world, in_background):
    s = world.s
    both = _view(s, "both", f"SELECT a.id, b.amount FROM {s}.a JOIN {s}.b ON a.id = b.id")
    for table in "ab":
        world.adapter.load(s, table, FIRST, columns=COLUMNS, config={})
    world.as_node(f"CREATE VIEW {s}.both AS {both.sql}")
    loaders = {table: PostgresAdapter(_Session(world.node).connection) for table in "ab"}

    def loads(table):
        for _ in range(12):
            loaders[table].load(s, table, SECOND, columns=COLUMNS, config={}, views=[both])

    started = [in_background(lambda table=table: loads(table)) for table in loaders]
    for _, thread in started:
        thread.join(30)
    for adapter in loaders.values():
        adapter.close()
    assert [results for results, _ in started] == [[None], [None]]
    assert world.as_node(f"SELECT id, amount FROM {s}.both ORDER BY 1") == [(3, 30), (4, 40)]


# --- what changes while a load waits for a reader ---------------------------


def test_a_right_revoked_while_a_load_waits_stays_revoked(world, load, waiting_load):
    s, reader = world.s, world.reader
    load(FIRST)
    view = _view(s, "v", f"SELECT id FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node(f"GRANT SELECT ON {s}.t, {s}.v TO {world.person}, {reader}")
    results, loading = waiting_load(f"{s}.t", views=[view])
    world.as_node(f"REVOKE SELECT ON {s}.t, {s}.v FROM {reader}")
    world.as_person("COMMIT")
    loading.join(20)
    assert results == [None]
    for name in ("t", "v"):
        assert world.admin(f"SELECT has_table_privilege('{reader}', '{s}.{name}', 'SELECT')") == [(False,)]
        assert world.admin(f"SELECT has_table_privilege('{world.person}', '{s}.{name}', 'SELECT')") == [(True,)]


@pytest.mark.parametrize("share", [0.8, 5], ids=["patient", "no longer patient"])
def test_a_revoke_that_is_not_committed_yet_is_waited_for(world, load, in_background, monkeypatch, share):
    monkeypatch.setattr(swap, "_LOCK_SHARE", share)
    s, reader = world.s, world.reader
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {reader}")
    world.as_node("BEGIN")
    world.as_node(f"REVOKE SELECT ON {s}.t FROM {reader}")
    results, loading = in_background(load)
    time.sleep(0.5)
    world.as_node("COMMIT")
    loading.join(20)
    assert results == [None]
    assert world.admin(f"SELECT has_table_privilege('{reader}', '{s}.t', 'SELECT')") == [(False,)]


def test_an_owned_view_dropped_while_a_load_waits_for_it_stays_away(world, load, in_background):
    s = world.s
    load(FIRST)
    view = _view(s, "v", f"SELECT id FROM {s}.t")
    world.as_node(f"CREATE VIEW {s}.v AS {view.sql}")
    world.as_node("BEGIN")
    world.as_node(f"DROP VIEW {s}.v")
    results, loading = in_background(lambda: load(views=[view]))
    _wait_for_locks(world, 1)
    world.as_node("COMMIT")
    loading.join(20)
    assert results == [None]
    assert _relations(world) == ["t"]
    assert world.as_node(f"SELECT id FROM {s}.t ORDER BY 1") == [(3,), (4,)]


@pytest.mark.parametrize("held,named", [("{s}.t", "{s}.t"), ("{desk}.my_copy", "what depends on {s}.t")])
def test_a_login_with_a_lock_timeout_of_its_own_gives_up_after_it(world, load, refused, held, named):
    s, desk = world.s, world.desk
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    world.as_person(f"CREATE MATERIALIZED VIEW {desk}.my_copy AS SELECT id FROM {s}.t")
    world.adapter.fetch("SELECT set_config('lock_timeout', '1000', false)")
    world.as_person("BEGIN")
    world.as_person(f"SELECT * FROM {held.format(s=s, desk=desk)}")
    started = time.monotonic()
    message = refused()
    took = time.monotonic() - started
    world.as_person("COMMIT")
    assert f"another session uses {named.format(s=s)}" in message and "lock_timeout" in message
    assert 1 < took < 1.9
    load(SECOND)


def test_a_lock_timeout_of_the_login_is_for_one_wait_not_for_all(world, load, in_background):
    """The load waits a second for a right to be committed, then half a second for a reader of a copy."""
    s, desk = world.s, world.desk
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    world.as_person(f"CREATE MATERIALIZED VIEW {desk}.my_copy AS SELECT id FROM {s}.t")
    world.adapter.fetch("SELECT set_config('lock_timeout', '1300', false)")
    world.as_person("BEGIN")
    world.as_person(f"SELECT * FROM {desk}.my_copy")
    world.as_node("BEGIN")
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.reader}")
    results, loading = in_background(load)
    time.sleep(1)
    world.as_node("COMMIT")
    time.sleep(1)
    world.as_person("COMMIT")
    loading.join(20)
    assert results == [None]


def test_a_revoke_during_the_swap_is_refused_and_not_undone_in_silence(world, load, in_background, monkeypatch):
    """It arrives after the rights are locked and before the old table is dropped."""
    s, reader = world.s, world.reader
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {reader}")
    revoked, read_the_parts = [], swap._parts_deleted

    def and_then_a_revoke(*args):
        parts = read_the_parts(*args)
        done, _ = in_background(lambda: world.as_node(f"REVOKE SELECT ON {s}.t FROM {reader}"))
        revoked.append(done)
        time.sleep(0.3)
        return parts

    monkeypatch.setattr(swap, "_parts_deleted", and_then_a_revoke)
    load(SECOND)
    _wait_until(lambda: revoked[0])
    assert isinstance(revoked[0][0], psycopg2.Error)
    assert world.admin(f"SELECT has_table_privilege('{reader}', '{s}.t', 'SELECT')") == [(True,)]


def test_a_login_whose_transactions_keep_one_snapshot_sees_what_changed_while_it_waited(world, load, waiting_load):
    s, reader = world.s, world.reader
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}, {reader}")
    world.adapter.fetch("SELECT set_config('default_transaction_isolation', 'repeatable read', false)")
    results, loading = waiting_load(f"{s}.t")
    world.as_node(f"REVOKE SELECT ON {s}.t FROM {reader}")
    world.as_person("COMMIT")
    loading.join(10)
    assert results == [None]
    assert world.admin(f"SELECT has_table_privilege('{reader}', '{s}.t', 'SELECT')") == [(False,)]


def test_a_policy_of_another_table_dropped_during_a_load_stays_dropped(world, load, in_background):
    s, reader = world.s, world.reader
    load(FIRST)
    world.as_node(f"CREATE TABLE {s}.orders (id bigint)")
    world.as_node(f"INSERT INTO {s}.orders VALUES (3), (7)")
    world.as_node(f"GRANT SELECT ON {s}.orders, {s}.t TO {reader}")
    world.as_node(f"ALTER TABLE {s}.orders ENABLE ROW LEVEL SECURITY")
    world.as_node(f"CREATE POLICY known ON {s}.orders USING (id IN (SELECT id FROM {s}.t))")
    world.as_node("BEGIN")
    world.as_node(f"DROP POLICY known ON {s}.orders")
    results, loading = in_background(load)
    _wait_for_locks(world, 1)
    world.as_node("COMMIT")
    loading.join(20)
    assert results == [None]
    assert world.as_reader(f"SELECT id FROM {s}.orders") == []


def test_a_policy_on_a_table_of_another_login_fails_the_run_by_name(world, load, refused):
    """Only that login can create the policy again, and without it the rows it guards change."""
    s, desk = world.s, world.desk
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    world.as_person(f"CREATE TABLE {desk}.orders (id bigint)")
    world.as_person(f"CREATE POLICY known ON {desk}.orders USING (id IN (SELECT id FROM {s}.t))")
    message = refused()
    assert f"{desk}.orders that read {s}.t cannot be kept, so the old table stays" in message


def test_a_view_committed_on_a_hand_made_view_during_the_drop_is_logged(world, load, in_background, caplog):
    s, desk = world.s, world.desk
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    world.as_person(f"CREATE VIEW {desk}.my_view AS SELECT id FROM {s}.t")
    world.as_person("BEGIN")
    world.as_person(f"CREATE VIEW {desk}.later AS SELECT id FROM {desk}.my_view")
    with caplog.at_level(logging.WARNING, logger="continuo_postgres_adapter"):
        results, loading = in_background(load)
        _wait_until(lambda: world.admin(
            f"SELECT count(*) > 0 FROM pg_stat_activity WHERE usename = '{world.node}' AND query LIKE 'DROP TABLE%'"
        ) == [(True,)])
        time.sleep(0.2)
        world.as_person("COMMIT")
        loading.join(20)
    assert results == [None]
    assert [line.split(" (owner")[0] for line in _deletions(caplog)] == [
        f"deleted view {desk}.later", f"deleted view {desk}.my_view",
    ]


def test_a_policy_set_just_before_a_load_is_there_after_it(world, load, in_background):
    s, reader = world.s, world.reader
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}, {reader}")
    world.as_person("BEGIN")
    world.as_person(f"SELECT * FROM {s}.t")
    secured, securing = in_background(lambda: world.as_node(
        f"BEGIN; ALTER TABLE {s}.t ENABLE ROW LEVEL SECURITY; "
        f"CREATE POLICY north_only ON {s}.t USING (region = 'north'); COMMIT"
    ))
    _wait_for_locks(world, 1)
    results, loading = in_background(load)
    _wait_for_locks(world, 2)
    world.as_person("COMMIT")
    securing.join(20)
    loading.join(20)
    assert (secured, results) == ([[]], [None])
    assert world.as_reader(f"SELECT id FROM {s}.t") == [(3,)]


def test_a_view_made_while_a_load_waits_is_logged_when_it_is_deleted(world, load, waiting_load, caplog):
    s, desk = world.s, world.desk
    load(FIRST)
    world.as_node(f"GRANT SELECT ON {s}.t TO {world.person}")
    with caplog.at_level(logging.WARNING, logger="continuo_postgres_adapter"):
        results, loading = waiting_load(f"{s}.t")
        world.as_person(f"CREATE VIEW {desk}.late AS SELECT id FROM {s}.t")
        world.as_person("COMMIT")
        loading.join(20)
    assert results == [None]
    assert _deletions(caplog) == [
        f"deleted view {desk}.late (owner {world.person}), and did not create it again: "
        f"a load of {s}.t builds a new table"
    ]
