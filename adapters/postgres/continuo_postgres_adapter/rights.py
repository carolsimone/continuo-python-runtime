"""Who may do what with a table or view, read from the old one and given to the new one.

Postgres keeps rights on the object itself, so a new table has none of them:
its owner, the grants on it and on its columns, and its row-level security
policies. Losing one changes who can read which rows, so every one is carried
over, whoever set it, and one that cannot be is an error
(:class:`CannotCarryOver`) that ends the load with the old table in place.
"""
from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass

import psycopg2  # type: ignore[import-untyped]
from psycopg2 import sql as pg_sql  # type: ignore[import-untyped]

from continuo_postgres_adapter.cursor import Cursor, held_by_another


class CannotCarryOver(RuntimeError):
    """The new table cannot get something the old one has, so the old table stays."""


@contextlib.contextmanager
def naming(failure: str) -> Iterator[None]:
    """Turn postgres's refusal into a :class:`CannotCarryOver` that begins with *failure*.

    A lock that another session holds is no refusal: the swap is tried again.
    """
    try:
        yield
    except psycopg2.Error as exc:
        if held_by_another(exc):
            raise
        raise CannotCarryOver(f"{failure}, so the old table stays: {str(exc).strip()}") from exc


@dataclass(frozen=True)
class Grant:
    """One right on a relation, or on one *column* of it. *grantee* is None for ``PUBLIC``."""

    column: str | None
    grantee: str | None
    privilege: str
    grantable: bool

    def __str__(self) -> str:
        where = f" on column {self.column}" if self.column is not None else ""
        return f"the right {self.privilege}{where} for {self.grantee or 'PUBLIC'}"


@dataclass(frozen=True)
class Rights:
    """A relation's owner, every grant on it, whether its rows are secured, and a view's ``WITH`` options."""

    owner: str
    row_security: bool
    force_row_security: bool
    options: tuple[str, ...]
    grants: frozenset[Grant]


@dataclass(frozen=True)
class Policy:
    """A row-level security policy of the table ``schema.table``, its expressions as postgres prints them."""

    table_oid: int
    schema: str
    table: str
    name: str
    permissive: bool
    command: str
    roles: tuple[str | None, ...]
    using: str | None
    check: str | None


# A relation nobody changed the rights of has no list: its owner's default rights stand in for it.
_RIGHTS_SQL = """
SELECT pg_get_userbyid(c.relowner), c.relrowsecurity, c.relforcerowsecurity, COALESCE(c.reloptions, '{}'),
       COALESCE((SELECT json_agg(json_build_array(a.col, r.rolname, a.privilege_type, a.is_grantable))
                 FROM (SELECT NULL::name AS col, acl.*
                       FROM aclexplode(COALESCE(c.relacl, acldefault('r', c.relowner))) acl
                       UNION ALL
                       SELECT att.attname, acl.*
                       FROM pg_attribute att CROSS JOIN LATERAL aclexplode(att.attacl) acl
                       WHERE att.attrelid = c.oid AND att.attnum > 0 AND NOT att.attisdropped) a
                 LEFT JOIN pg_roles r ON r.oid = a.grantee), '[]')
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.oid = to_regclass(format('%%I.%%I', %(schema)s::text, %(name)s::text))
"""

_COMMANDS = {"*": "ALL", "r": "SELECT", "a": "INSERT", "w": "UPDATE", "d": "DELETE"}

_POLICIES_SQL = """
SELECT c.oid, n.nspname, c.relname, p.polname, p.polpermissive, p.polcmd::text,
       ARRAY(SELECT CASE WHEN role = 0 THEN NULL ELSE pg_get_userbyid(role)::text END
             FROM unnest(p.polroles) role),
       pg_get_expr(p.polqual, p.polrelid), pg_get_expr(p.polwithcheck, p.polrelid)
FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE p.polrelid = %(table)s OR p.oid = ANY(%(policies)s)
ORDER BY 2, 3, 4
"""


def read_rights(cur: Cursor, schema: str, name: str) -> Rights:
    """The rights of the table or view ``schema.name``."""
    ((owner, row_security, force_row_security, options, grants),) = cur.ask(
        _RIGHTS_SQL, {"schema": schema, "name": name}
    )
    return Rights(
        owner, row_security, force_row_security, tuple(options), frozenset(Grant(*grant) for grant in grants)
    )


def restore_rights(cur: Cursor, schema: str, name: str, rights: Rights, *, view: bool = False) -> None:
    """Give the new table or view ``schema.name`` exactly *rights*, no more and no less.

    A new relation can have rights the old one lacks, from ``ALTER DEFAULT
    PRIVILEGES``; those are revoked first. The owner comes before the grants,
    because a change of owner moves the owner's own rights.
    """
    target = pg_sql.Identifier(schema, name)
    kind = pg_sql.SQL("VIEW" if view else "TABLE")
    has = read_rights(cur, schema, name)
    if has.owner != rights.owner:
        with naming(f"the owner {rights.owner} of {schema}.{name} cannot be kept"):
            cur.execute(pg_sql.SQL("ALTER {} {} OWNER TO {}").format(
                kind, target, pg_sql.Identifier(rights.owner)
            ))
        has = read_rights(cur, schema, name)
    for grant in sorted(has.grants - rights.grants, key=str):
        cur.execute(pg_sql.SQL("REVOKE {} ON TABLE {} FROM {}").format(
            _privilege(grant), target, _role(grant.grantee)
        ))
    for grant in sorted(rights.grants - has.grants, key=str):
        with naming(f"{grant} on {schema}.{name} cannot be kept"):
            cur.execute(pg_sql.SQL("GRANT {} ON TABLE {} TO {}{}").format(
                _privilege(grant), target, _role(grant.grantee),
                pg_sql.SQL(" WITH GRANT OPTION" if grant.grantable else ""),
            ))
    if rights.row_security:
        cur.execute(pg_sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(target))
    if rights.force_row_security:
        cur.execute(pg_sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(target))


def read_policies(cur: Cursor, *, table: int | None = None, policies: Sequence[int] = ()) -> list[Policy]:
    """The policies of the table with the oid *table*, and the ones with the oids *policies*.

    Postgres prints a name in an expression without its schema when the search
    path finds it, so *cur* must create them again with the same search path.
    """
    return [
        Policy(oid, schema, name, policy, permissive, _COMMANDS[command], tuple(roles), using, check)
        for oid, schema, name, policy, permissive, command, roles, using, check
        in cur.ask(_POLICIES_SQL, {"table": table, "policies": list(policies)})
    ]


def create_policy(cur: Cursor, policy: Policy) -> None:
    """Create *policy* on the table that has its table's name now."""
    statement = pg_sql.SQL("CREATE POLICY {} ON {} AS {} FOR {} TO {}").format(
        pg_sql.Identifier(policy.name),
        pg_sql.Identifier(policy.schema, policy.table),
        pg_sql.SQL("PERMISSIVE" if policy.permissive else "RESTRICTIVE"),
        pg_sql.SQL(policy.command),
        pg_sql.SQL(", ").join(_role(role) for role in policy.roles),
    )
    if policy.using is not None:
        statement += pg_sql.SQL(" USING (") + pg_sql.SQL(policy.using) + pg_sql.SQL(")")
    if policy.check is not None:
        statement += pg_sql.SQL(" WITH CHECK (") + pg_sql.SQL(policy.check) + pg_sql.SQL(")")
    with naming(f"the policy {policy.name} of {policy.schema}.{policy.table} cannot be kept"):
        cur.execute(statement)


def _privilege(grant: Grant) -> pg_sql.Composable:
    """``SELECT`` or ``SELECT (column)``; the word itself comes from postgres's own ``aclexplode``."""
    word = pg_sql.SQL(grant.privilege)
    if grant.column is None:
        return word
    return pg_sql.SQL("{} ({})").format(word, pg_sql.Identifier(grant.column))


def _role(name: str | None) -> pg_sql.Composable:
    return pg_sql.SQL("PUBLIC") if name is None else pg_sql.Identifier(name)
