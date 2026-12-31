"""The objects that depend on a table, from ``pg_depend``.

:func:`dependents_named` finds the table by name in any letter case, for the
port's ``dependents``; :func:`dependents_of` takes the one table a load replaces.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from continuo_engine_contract.port import Dependent  # type: ignore[import-untyped]

from continuo_postgres_adapter.cursor import Cursor

# Every object that depends on a table, found by following pg_depend's normal
# dependencies (deptype 'n'), the ones DROP ... CASCADE follows. The walk's
# nodes are (class, object, subid): subid 0 is the whole object, a positive
# subid one column of a table or composite type. A column a cascade drops leaves
# its table in place, so from a column node only the dependencies on that column
# are followed, and the table itself is still listed. A view's dependency is
# recorded on its _RETURN rewrite rule, so the walk steps from the rule to the
# view it belongs to. The expression of a generated column (a pg_attrdef row) is
# dropped together with its column, so the walk steps from it to that column. A
# table that has a column of the walked table's row type, or of an array of it,
# depends on that type (pg_type), not on the table, so a whole-table step also
# follows the dependencies on its reltype and typarray. What a type the walk
# reaches (a domain, a range) internally owns (deptype 'i': its array type, its
# multirange type, its constructor functions and casts) is dropped with it, so a
# pg_type step also follows every internal dependency on it. A partition, a
# sequence owned by a column (deptype 'a'), an identity sequence and an
# internally owned object are parts of their owner, yet what reads them is
# dropped with it: the walk steps through them without adding a level, and lists
# none of them. The table's own indexes and triggers are automatic dependencies
# that nothing reads, so the walk does not follow them. The depth bound of 32
# keeps a dependency cycle from running forever, and ends a chain deeper than
# that unlisted.
_SQL = """
WITH RECURSIVE walk(classid, objid, subid, depth) AS (
    SELECT 'pg_class'::regclass::oid, c.oid, 0, 0
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE <anchor> AND c.relkind IN ('r', 'p')
  UNION
    SELECT CASE WHEN rw.oid IS NULL AND gad.oid IS NULL THEN dep.classid ELSE 'pg_class'::regclass::oid END,
           CASE WHEN rw.oid IS NOT NULL THEN rw.ev_class
                WHEN gad.oid IS NOT NULL THEN gad.adrelid
                ELSE dep.objid END,
           CASE WHEN rw.oid IS NOT NULL THEN 0
                WHEN gad.oid IS NOT NULL THEN gad.adnum::int
                ELSE dep.objsubid END,
           w.depth + CASE WHEN dep.deptype IN ('a', 'i') THEN 0 ELSE 1 END
    FROM walk w
    LEFT JOIN pg_class wc
      ON w.classid = 'pg_class'::regclass::oid AND w.subid = 0 AND wc.oid = w.objid
    LEFT JOIN pg_type rowtype ON rowtype.oid = wc.reltype
    JOIN pg_depend dep
      ON (dep.refclassid = w.classid AND dep.refobjid = w.objid
          AND (w.subid = 0 OR dep.refobjsubid = w.subid))
      OR (dep.refclassid = 'pg_type'::regclass::oid
          AND dep.refobjid IN (rowtype.oid, rowtype.typarray))
    LEFT JOIN pg_class dc
      ON dep.classid = 'pg_class'::regclass::oid AND dc.oid = dep.objid
    LEFT JOIN pg_rewrite rw
      ON dep.classid = 'pg_rewrite'::regclass::oid AND rw.oid = dep.objid AND rw.rulename = '_RETURN'
    LEFT JOIN pg_attrdef gad
      ON dep.classid = 'pg_attrdef'::regclass::oid AND gad.oid = dep.objid
     AND EXISTS (SELECT 1 FROM pg_attribute ga
                 WHERE ga.attrelid = gad.adrelid AND ga.attnum = gad.adnum AND ga.attgenerated <> '')
    WHERE w.depth < 32
      AND (dep.deptype = 'n'
           OR (dep.deptype IN ('a', 'i') AND dc.relkind = 'S')
           OR (dep.deptype = 'a' AND dc.relkind IN ('r', 'p', 'f') AND dc.relispartition)
           OR (dep.deptype = 'i' AND w.classid = 'pg_type'::regclass::oid AND dep.refclassid = w.classid))
      AND (rw.oid IS NULL OR rw.ev_class <> w.objid)
)
SELECT found.catalog,
       CASE found.catalog WHEN 'pg_class' THEN c.relkind::text WHEN 'pg_proc' THEN p.prokind::text ELSE '' END,
       COALESCE(n.nspname, ''),
       CASE found.catalog
           WHEN 'pg_class' THEN c.relname
           WHEN 'pg_proc' THEN p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')'
           WHEN 'pg_constraint' THEN
               CASE WHEN k.conrelid = 0 THEN k.conname || ' on ' || format_type(k.contypid, NULL)
                    ELSE k.conname || ' on ' || t.relname END
           WHEN 'pg_policy' THEN pol.polname || ' on ' || t.relname
           WHEN 'pg_rewrite' THEN rw.rulename || ' on ' || t.relname
           ELSE pg_describe_object(found.classid, found.objid, 0)
       END,
       COALESCE(pg_get_userbyid(COALESCE(c.relowner, p.proowner, t.relowner)), ''),
       found.depth,
       found.longest,
       found.objid,
       ARRAY(SELECT att.attname::text FROM pg_attribute att
             WHERE found.catalog = 'pg_class' AND att.attrelid = found.objid AND att.attnum = ANY(found.lost)
             ORDER BY att.attnum),
       NULLIF(COALESCE(c.oid, k.conrelid, pol.polrelid, rw.ev_class, tg.tgrelid, ad.adrelid), 0)
FROM (
    SELECT classid, objid, classid::regclass::text AS catalog, min(depth) AS depth, max(depth) AS longest,
           CASE WHEN min(subid) = 0 THEN '{}' ELSE array_agg(subid) END AS lost
    FROM walk
    GROUP BY classid, objid
    HAVING min(depth) > 0
) found
LEFT JOIN pg_class c ON found.catalog = 'pg_class' AND c.oid = found.objid
LEFT JOIN pg_proc p ON found.catalog = 'pg_proc' AND p.oid = found.objid
LEFT JOIN pg_constraint k ON found.catalog = 'pg_constraint' AND k.oid = found.objid
LEFT JOIN pg_policy pol ON found.catalog = 'pg_policy' AND pol.oid = found.objid
LEFT JOIN pg_rewrite rw ON found.catalog = 'pg_rewrite' AND rw.oid = found.objid
LEFT JOIN pg_attrdef ad ON found.catalog = 'pg_attrdef' AND ad.oid = found.objid
LEFT JOIN pg_trigger tg ON found.catalog = 'pg_trigger' AND tg.oid = found.objid
LEFT JOIN pg_class t ON t.oid = COALESCE(k.conrelid, pol.polrelid, rw.ev_class)
LEFT JOIN pg_namespace n ON n.oid = COALESCE(c.relnamespace, p.pronamespace, t.relnamespace)
-- a sequence, a partition and the per-partition copy of a foreign key are parts of their owner
WHERE NOT (found.catalog = 'pg_class'
           AND (c.relkind = 'S' OR (c.relkind IN ('r', 'p', 'f') AND c.relispartition)))
-- so is whatever a type internally owns (its array and multirange types, its constructor functions and
-- casts), except a composite type's own pg_class row
  AND NOT (found.catalog <> 'pg_class'
           AND EXISTS (SELECT 1 FROM pg_depend own
                       WHERE own.classid = found.classid AND own.objid = found.objid
                         AND own.deptype = 'i' AND own.refclassid = 'pg_type'::regclass::oid))
  AND NOT (found.catalog = 'pg_constraint' AND k.conparentid <> 0)
-- a constraint, default, policy, rule or trigger of the table itself is part of the table
  AND NOT COALESCE(COALESCE(k.conrelid, ad.adrelid, pol.polrelid, rw.ev_class, tg.tgrelid) IN (
           SELECT objid FROM walk WHERE depth = 0 AND classid = 'pg_class'::regclass::oid), false)
ORDER BY found.depth, 3, 4
"""

_BY_NAME = "lower(n.nspname) = lower(%(schema)s) AND lower(c.relname) = lower(%(table)s)"
_BY_OID = "c.oid = %(oid)s"


@dataclass(frozen=True)
class CatalogDependent:
    """A dependent with its place in the catalog: *oid* is its row in *catalog* (``pg_class``, ``pg_policy``, ...).

    *longest* is the length of the longest path to it from the table, so an
    object always has a larger one than everything it reads. *lost_columns* are
    the columns that a drop of the table takes from a dependent that itself
    stays: another table, or a composite type, with a column of the table's row
    type. They are empty for a dependent that is deleted whole. *relation* is the
    oid of the relation that it is or is part of, such as the other table of a
    foreign key; a function or a type has none.
    """

    dependent: Dependent
    catalog: str
    oid: int
    longest: int
    lost_columns: tuple[str, ...]
    relation: int | None

    @property
    def key(self) -> tuple[str, str]:
        """Its schema and name."""
        return (self.dependent.schema, self.dependent.name)


def dependents_named(cur: Cursor, schema: str, table: str) -> list[CatalogDependent]:
    """The dependents of ``schema.table`` in any letter case, nearest first; none when it does not exist."""
    return _listed(cur, _BY_NAME, {"schema": schema, "table": table})


def dependents_of(cur: Cursor, oid: int) -> list[CatalogDependent]:
    """The dependents of the table *oid*, nearest first."""
    return _listed(cur, _BY_OID, {"oid": oid})


def _listed(cur: Cursor, anchor: str, values: dict[str, Any]) -> list[CatalogDependent]:
    rows = cur.ask(_SQL.replace("<anchor>", anchor), values)
    return [
        CatalogDependent(
            Dependent(schema, name, dependent_kind(catalog, subkind), owner or "", depth),
            catalog, oid, longest, tuple(lost_columns), relation,
        )
        for catalog, subkind, schema, name, owner, depth, longest, oid, lost_columns, relation in rows
    ]


def dependent_kind(catalog: str, subkind: str) -> str:
    """The contract's kind for a catalog row: *subkind* is ``relkind`` for ``pg_class``, ``prokind`` for ``pg_proc``.

    A ``pg_class`` row that is no table, view or materialized view (a composite
    type, an index) is ``other``.
    """
    if catalog == "pg_class":
        return {"v": "view", "m": "materialized_view", "r": "table", "p": "table", "f": "table"}.get(
            subkind, "other"
        )
    if catalog == "pg_proc":
        return "procedure" if subkind == "p" else "function"
    return {"pg_constraint": "constraint", "pg_policy": "policy", "pg_rewrite": "rule"}.get(catalog, "other")
