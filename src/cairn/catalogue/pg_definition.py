"""The definition digest of a PostgreSQL catalogue.

The migration manifest pins the SHA-256 of a canonical, sorted
representation of what the two Cairn schemas define: tables and views,
columns, sequences, constraints, indexes, functions, triggers, types,
rewrite rules, row-security policies and table inheritance, each table's
access method by name (an index's is in its definition), read from
``pg_catalog`` (design, "Catalogue schema", revision 6). The
representation holds names, never OIDs, so the same baseline gives the same
digest in every database, whatever that database's OID history. It holds no
data, no privileges and no ownership: those are checked elsewhere.

Two catalogue states are deliberately left out. A constraint's validation
state (``convalidated``) is reported by the engine check instead. An index's
``indisvalid`` and ``indisready`` are build state, not definition. A
trigger's enabled state (``tgenabled``) is kept: it changes only through
``ALTER TABLE ... ENABLE`` or ``DISABLE TRIGGER``, a fresh build always has
``O``, and a disabled immutability trigger enforces nothing while its
definition reads the same. The same holds for the engine's own triggers
that enforce a foreign key, whose enabled state is kept too.

Every foreign key with a Cairn table on either side is kept, whatever
schema the other table is in: a key in another schema that references a
Cairn table can cascade a delete or update into it, or block one.

Three sections are empty for the baseline and are there so that adding to
them moves the digest: the rewrite rules on a Cairn table (an ``ON INSERT
DO ALSO`` rule runs further statements on every write), leaving out the
``_RETURN`` rule that is a view's own definition; the row-security
policies on a Cairn table; and every inheritance link with a Cairn table on
either side, whatever schema the other table is in (a child table in
another schema adds its rows to the parent's scans).

The ``pg_get_*def`` functions and ``format_type`` qualify a name only when
``search_path`` does not make it visible, and print literals according to a
few other settings. ``definition_document`` therefore pins those settings
for the transaction it runs in and restores them before it leaves, so the
caller's session settings cannot change the result. It pins the search path
before it calls any function, so a caller's path cannot put a function of
the same name in front of the one it means.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from typing import Any

import psycopg

SCHEMAS = ("cairn", "cairn_index")
# The pg_catalog relations the digest's queries read, every one; a test
# records the queries as they run and holds them to this list.
CATALOGUES = frozenset(
    {
        "pg_am",
        "pg_attrdef",
        "pg_attribute",
        "pg_class",
        "pg_collation",
        "pg_constraint",
        "pg_depend",
        "pg_enum",
        "pg_extension",
        "pg_index",
        "pg_inherits",
        "pg_language",
        "pg_namespace",
        "pg_policy",
        "pg_proc",
        "pg_rewrite",
        "pg_sequence",
        "pg_trigger",
        "pg_type",
    }
)
FORMAT = 2

# Each setting the deparsing functions read. search_path puts pg_temp
# last, so no temporary relation or type can make a built-in one invisible;
# it comes first, so that it is restored last. The names are constants
# written into SHOW.
_PINNED_SETTINGS = (
    ("search_path", "pg_catalog, pg_temp"),
    ("quote_all_identifiers", "off"),
    ("standard_conforming_strings", "on"),
    ("DateStyle", "ISO, MDY"),
    ("IntervalStyle", "postgres"),
    ("TimeZone", "UTC"),
    ("extra_float_digits", "1"),
    ("bytea_output", "hex"),
)

type Document = dict[str, Any]


def definition_digest(connection: psycopg.Connection[Any]) -> str:
    """The hex SHA-256 of ``definition_document``'s canonical JSON."""
    return sha256(canonical_json(definition_document(connection))).hexdigest()


def canonical_json(document: Document) -> bytes:
    return json.dumps(
        document, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def definition_document(connection: psycopg.Connection[Any]) -> Document:
    """The canonical structure the digest is taken over. Runs only SELECTs,
    in a transaction (or a savepoint, inside the caller's) it opens."""
    with _pinned(connection):
        return {
            "format": FORMAT,
            "schemas": _schemas(connection),
            "relations": _relations(connection),
            "sequences": _sequences(connection),
            "constraints": _constraints(connection),
            "indexes": _indexes(connection),
            "functions": _functions(connection),
            "triggers": _triggers(connection),
            "internal_triggers": _internal_triggers(connection),
            "types": _types(connection),
            "rules": _rules(connection),
            "policies": _policies(connection),
            "inheritance": _inheritance(connection),
        }


@contextmanager
def _pinned(connection: psycopg.Connection[Any]) -> Iterator[None]:
    """Nothing here resolves a name through the caller's search path: the
    values are saved with SHOW, which calls no function, the path is pinned
    with SET LOCAL before any function is called, and every function is
    named in pg_catalog. The path is restored last, after every call."""
    with connection.transaction():
        saved = [
            (name, _one(connection, f"SHOW {name}", None))
            for name, _ in _PINNED_SETTINGS
        ]
        connection.execute("SET LOCAL search_path = pg_catalog, pg_temp")
        for name, value in _PINNED_SETTINGS:
            connection.execute(
                "SELECT pg_catalog.set_config(%s, %s, true)", (name, value)
            )
        yield
        # SET LOCAL outlives a released savepoint, so a caller's own
        # transaction gets its values back explicitly.
        for name, value in reversed(saved):
            connection.execute(
                "SELECT pg_catalog.set_config(%s, %s, true)", (name, value)
            )


def _one(connection: psycopg.Connection[Any], query: str, parameters: Any) -> Any:
    row = connection.execute(query, parameters).fetchone()
    if row is None:
        raise RuntimeError(f"no row from {query!r}")
    return row[0]


def _rows(connection: psycopg.Connection[Any], query: str) -> list[tuple[Any, ...]]:
    return connection.execute(query, (list(SCHEMAS),)).fetchall()


def _sorted(items: list[Document], *keys: str) -> list[Document]:
    return sorted(items, key=lambda item: tuple(str(item[key]) for key in keys))


def _schemas(connection: psycopg.Connection[Any]) -> list[str]:
    rows = _rows(
        connection,
        "SELECT nspname::text FROM pg_catalog.pg_namespace "
        "WHERE nspname = ANY(%s::text[])",
    )
    return sorted(row[0] for row in rows)


_RELATIONS = """
SELECT c.oid, n.nspname::text, c.relname::text, c.relkind::text,
       c.relpersistence::text, c.relrowsecurity, c.relforcerowsecurity,
       CASE WHEN c.relkind IN ('v', 'm')
            THEN pg_catalog.pg_get_viewdef(c.oid) END,
       am.amname::text
FROM pg_catalog.pg_class c
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_am am ON am.oid = c.relam
WHERE n.nspname = ANY(%s::text[]) AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'c')
"""

# A column of an extension's type (pgvector's vector, slice 6) records the
# extension, the type's name and its modifier, and neither its display nor
# its schema: a DBA chooses the schema, and ALTER EXTENSION ... SET SCHEMA
# moves it under the columns. The extension's version is the start-up
# proof's to check. Every column records its storage (STORAGE PLAIN).
_COLUMNS = """
SELECT a.attrelid, a.attname::text,
       pg_catalog.format_type(a.atttypid, a.atttypmod),
       tn.nspname::text, t.typname::text, a.atttypmod, a.attndims,
       a.attnotnull, cn.nspname::text, co.collname::text,
       pg_catalog.pg_get_expr(d.adbin, d.adrelid),
       a.attidentity::text, a.attgenerated::text,
       (SELECT x.extname::text FROM pg_catalog.pg_depend xd
          JOIN pg_catalog.pg_extension x ON x.oid = xd.refobjid
         WHERE xd.classid = 'pg_catalog.pg_type'::pg_catalog.regclass
           AND xd.objid = t.oid AND xd.deptype = 'e'
           AND xd.refclassid = 'pg_catalog.pg_extension'::pg_catalog.regclass),
       a.attstorage::text
FROM pg_catalog.pg_attribute a
JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_type t ON t.oid = a.atttypid
JOIN pg_catalog.pg_namespace tn ON tn.oid = t.typnamespace
LEFT JOIN pg_catalog.pg_collation co ON co.oid = a.attcollation
LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace
LEFT JOIN pg_catalog.pg_attrdef d
  ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE n.nspname = ANY(%s::text[]) AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'c')
  AND a.attnum > 0 AND NOT a.attisdropped
ORDER BY a.attrelid, a.attnum
"""


def _relations(connection: psycopg.Connection[Any]) -> list[Document]:
    relations: dict[int, Document] = {}
    for (
        oid,
        schema,
        name,
        kind,
        persistence,
        row_security,
        force,
        view,
        access_method,
    ) in _rows(connection, _RELATIONS):
        relations[oid] = {
            "schema": schema,
            "name": name,
            "kind": kind,
            "persistence": persistence,
            "row_security": row_security,
            "force_row_security": force,
            "view_definition": view,
            "access_method": access_method,
            "columns": [],
        }
    # Ordered by attnum; the position kept is the ordinal among live
    # columns, so a dropped column leaves no trace.
    for (
        relation,
        name,
        display,
        type_schema,
        type_name,
        modifier,
        dimensions,
        not_null,
        collation_schema,
        collation,
        default,
        identity,
        generated,
        extension,
        storage,
    ) in _rows(connection, _COLUMNS):
        columns = relations[relation]["columns"]
        columns.append(
            {
                "position": len(columns) + 1,
                "name": name,
                "type": None if extension else display,
                "type_schema": None if extension else type_schema,
                "type_extension": extension,
                "type_name": type_name,
                "type_modifier": modifier,
                "storage": storage,
                "dimensions": dimensions,
                "not_null": not_null,
                "collation": (
                    None if collation is None else f"{collation_schema}.{collation}"
                ),
                "default": default,
                "identity": identity,
                "generated": generated,
            }
        )
    return _sorted(list(relations.values()), "schema", "name")


_SEQUENCES = """
SELECT n.nspname::text, c.relname::text, c.relpersistence::text,
       pg_catalog.format_type(s.seqtypid, NULL),
       s.seqstart, s.seqincrement, s.seqmax, s.seqmin, s.seqcache, s.seqcycle,
       on_.nspname::text, oc.relname::text, oa.attname::text, d.deptype::text
FROM pg_catalog.pg_sequence s
JOIN pg_catalog.pg_class c ON c.oid = s.seqrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
LEFT JOIN pg_catalog.pg_depend d
  ON d.classid = 'pg_catalog.pg_class'::pg_catalog.regclass AND d.objid = c.oid
 AND d.refclassid = 'pg_catalog.pg_class'::pg_catalog.regclass
 AND d.deptype IN ('a', 'i')
LEFT JOIN pg_catalog.pg_class oc ON oc.oid = d.refobjid
LEFT JOIN pg_catalog.pg_namespace on_ ON on_.oid = oc.relnamespace
LEFT JOIN pg_catalog.pg_attribute oa
  ON oa.attrelid = d.refobjid AND oa.attnum = d.refobjsubid
WHERE n.nspname = ANY(%s::text[])
"""


def _sequences(connection: psycopg.Connection[Any]) -> list[Document]:
    """Parameters only: the current value lives in the sequence itself and
    is data."""
    sequences = [
        {
            "schema": schema,
            "name": name,
            "persistence": persistence,
            "type": type_,
            "start": start,
            "increment": increment,
            "maximum": maximum,
            "minimum": minimum,
            "cache": cache,
            "cycle": cycle,
            "owned_by": (
                None
                if owner_table is None
                else {
                    "schema": owner_schema,
                    "table": owner_table,
                    "column": owner_column,
                    "dependency": dependency,
                }
            ),
        }
        for (
            schema,
            name,
            persistence,
            type_,
            start,
            increment,
            maximum,
            minimum,
            cache,
            cycle,
            owner_schema,
            owner_table,
            owner_column,
            dependency,
        ) in _rows(connection, _SEQUENCES)
    ]
    return _sorted(sequences, "schema", "name")


_CONSTRAINTS = """
SELECT n.nspname::text, rn.nspname::text, r.relname::text,
       tn.nspname::text, t.typname::text, k.conname::text, k.contype::text,
       pg_catalog.pg_get_constraintdef(k.oid), k.convalidated,
       k.condeferrable, k.condeferred, k.conislocal, k.coninhcount,
       k.connoinherit
FROM pg_catalog.pg_constraint k
JOIN pg_catalog.pg_namespace n ON n.oid = k.connamespace
LEFT JOIN pg_catalog.pg_class r ON r.oid = k.conrelid
LEFT JOIN pg_catalog.pg_namespace rn ON rn.oid = r.relnamespace
LEFT JOIN pg_catalog.pg_type t ON t.oid = k.contypid
LEFT JOIN pg_catalog.pg_namespace tn ON tn.oid = t.typnamespace
LEFT JOIN pg_catalog.pg_class f ON f.oid = k.confrelid
LEFT JOIN pg_catalog.pg_namespace fn ON fn.oid = f.relnamespace
WHERE n.nspname = ANY(%(schemas)s::text[])
   OR (k.contype = 'f' AND fn.nspname = ANY(%(schemas)s::text[]))
"""

# What pg_get_constraintdef appends, and only then, to a constraint whose
# convalidated is false (ruleutils.c, pg_get_constraintdef_worker).
_NOT_VALID = " NOT VALID"


def _constraints(connection: psycopg.Connection[Any]) -> list[Document]:
    constraints = []
    for (
        schema,
        table_schema,
        table,
        type_schema,
        type_name,
        name,
        kind,
        definition,
        validated,
        deferrable,
        deferred,
        local,
        inherited,
        no_inherit,
    ) in connection.execute(_CONSTRAINTS, {"schemas": list(SCHEMAS)}):
        if not validated and definition.endswith(_NOT_VALID):
            definition = definition.removesuffix(_NOT_VALID)
        constraints.append(
            {
                "schema": schema,
                "on": (
                    f"{table_schema}.{table}"
                    if table is not None
                    else f"{type_schema}.{type_name}"
                ),
                "on_kind": "table" if table is not None else "type",
                "name": name,
                "kind": kind,
                "definition": definition,
                "deferrable": deferrable,
                "deferred": deferred,
                "local": local,
                "inherited": inherited,
                "no_inherit": no_inherit,
            }
        )
    return _sorted(constraints, "on", "name", "kind")


_INDEXES = """
SELECT n.nspname::text, c.relname::text, tn.nspname::text, t.relname::text,
       pg_catalog.pg_get_indexdef(i.indexrelid), i.indisunique,
       i.indisprimary, i.indisexclusion, i.indimmediate, i.indnullsnotdistinct,
       c.relpersistence::text
FROM pg_catalog.pg_index i
JOIN pg_catalog.pg_class c ON c.oid = i.indexrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_class t ON t.oid = i.indrelid
JOIN pg_catalog.pg_namespace tn ON tn.oid = t.relnamespace
WHERE n.nspname = ANY(%s::text[])
"""


def _indexes(connection: psycopg.Connection[Any]) -> list[Document]:
    indexes = [
        {
            "schema": schema,
            "name": name,
            "table": f"{table_schema}.{table}",
            "definition": definition,
            "unique": unique,
            "primary": primary,
            "exclusion": exclusion,
            "immediate": immediate,
            "nulls_not_distinct": nulls_not_distinct,
            "persistence": persistence,
        }
        for (
            schema,
            name,
            table_schema,
            table,
            definition,
            unique,
            primary,
            exclusion,
            immediate,
            nulls_not_distinct,
            persistence,
        ) in _rows(connection, _INDEXES)
    ]
    return _sorted(indexes, "schema", "name")


_FUNCTIONS = """
SELECT n.nspname::text, p.proname::text,
       pg_catalog.pg_get_function_identity_arguments(p.oid),
       pg_catalog.pg_get_function_arguments(p.oid),
       pg_catalog.pg_get_function_result(p.oid),
       l.lanname::text, p.prokind::text, p.provolatile::text,
       p.proparallel::text, p.proisstrict, p.prosecdef, p.proleakproof,
       p.proretset, p.procost::text, p.prorows::text,
       p.proconfig::text[], p.prosrc,
       CASE WHEN p.prosqlbody IS NOT NULL
            THEN pg_catalog.pg_get_function_sqlbody(p.oid) END
FROM pg_catalog.pg_proc p
JOIN pg_catalog.pg_namespace n ON n.oid = p.pronamespace
JOIN pg_catalog.pg_language l ON l.oid = p.prolang
WHERE n.nspname = ANY(%s::text[])
"""


def _functions(connection: psycopg.Connection[Any]) -> list[Document]:
    functions = [
        {
            "schema": schema,
            "name": name,
            "identity_arguments": identity,
            "arguments": arguments,
            "result": result,
            "language": language,
            "kind": kind,
            "volatility": volatility,
            "parallel": parallel,
            "strict": strict,
            "security_definer": definer,
            "leakproof": leakproof,
            "returns_set": returns_set,
            "cost": cost,
            "rows": rows,
            # In declared order: a later SET of the same name wins.
            "config": config,
            "body": body,
            "sql_body": sql_body,
        }
        for (
            schema,
            name,
            identity,
            arguments,
            result,
            language,
            kind,
            volatility,
            parallel,
            strict,
            definer,
            leakproof,
            returns_set,
            cost,
            rows,
            config,
            body,
            sql_body,
        ) in _rows(connection, _FUNCTIONS)
    ]
    return _sorted(functions, "schema", "name", "identity_arguments")


# Internal triggers are the ones PostgreSQL creates for foreign keys. Their
# names carry an OID, and the constraint they serve is in the document.
_TRIGGERS = """
SELECT n.nspname::text, c.relname::text, g.tgname::text,
       pg_catalog.pg_get_triggerdef(g.oid), g.tgenabled::text
FROM pg_catalog.pg_trigger g
JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%s::text[]) AND NOT g.tgisinternal
"""


def _triggers(connection: psycopg.Connection[Any]) -> list[Document]:
    triggers = [
        {
            "table": f"{schema}.{table}",
            "name": name,
            "definition": definition,
            "enabled": enabled,
        }
        for schema, table, name, definition, enabled in _rows(connection, _TRIGGERS)
    ]
    return _sorted(triggers, "table", "name")


# The engine's own triggers on a Cairn table, the ones a foreign key makes on
# its referencing and its referenced table: only their enabled state, which
# ALTER TABLE ... DISABLE TRIGGER ALL changes, and which ENABLE TRIGGER USER
# does not restore. A disabled one leaves its key unenforced while the
# constraint reads the same. Each is named by its constraint, the
# constraint's table and its function, never by its own name, which holds
# an OID.
_INTERNAL_TRIGGERS = """
SELECT n.nspname::text, c.relname::text, kn.nspname::text, kc.relname::text,
       k.conname::text, fn.nspname::text, f.proname::text, g.tgenabled::text
FROM pg_catalog.pg_trigger g
JOIN pg_catalog.pg_class c ON c.oid = g.tgrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
JOIN pg_catalog.pg_proc f ON f.oid = g.tgfoid
JOIN pg_catalog.pg_namespace fn ON fn.oid = f.pronamespace
LEFT JOIN pg_catalog.pg_constraint k ON k.oid = g.tgconstraint
LEFT JOIN pg_catalog.pg_class kc ON kc.oid = k.conrelid
LEFT JOIN pg_catalog.pg_namespace kn ON kn.oid = kc.relnamespace
WHERE n.nspname = ANY(%s::text[]) AND g.tgisinternal
"""


def _internal_triggers(connection: psycopg.Connection[Any]) -> list[Document]:
    triggers = [
        {
            "table": f"{schema}.{table}",
            "constraint": f"{constraint_schema}.{constraint_table}.{constraint}",
            "function": f"{function_schema}.{function}",
            "enabled": enabled,
        }
        for (
            schema,
            table,
            constraint_schema,
            constraint_table,
            constraint,
            function_schema,
            function,
            enabled,
        ) in _rows(connection, _INTERNAL_TRIGGERS)
    ]
    return _sorted(triggers, "table", "constraint", "function", "enabled")


# Types a schema defines in its own right: not the row type of a relation
# (a composite type is a relation of kind 'c', with its attributes as
# columns) and not the array type PostgreSQL makes beside each type.
_TYPES = """
SELECT n.nspname::text, t.typname::text, t.typtype::text,
       CASE WHEN t.typtype = 'd'
            THEN pg_catalog.format_type(t.typbasetype, t.typtypmod) END,
       t.typnotnull, t.typdefault,
       cn.nspname::text, co.collname::text,
       array(SELECT e.enumlabel::text FROM pg_catalog.pg_enum e
             WHERE e.enumtypid = t.oid ORDER BY e.enumsortorder)
FROM pg_catalog.pg_type t
JOIN pg_catalog.pg_namespace n ON n.oid = t.typnamespace
LEFT JOIN pg_catalog.pg_collation co ON co.oid = t.typcollation
LEFT JOIN pg_catalog.pg_namespace cn ON cn.oid = co.collnamespace
WHERE n.nspname = ANY(%s::text[])
  AND t.typrelid = 0
  AND NOT (t.typcategory = 'A' AND t.typelem <> 0)
"""


def _types(connection: psycopg.Connection[Any]) -> list[Document]:
    types = [
        {
            "schema": schema,
            "name": name,
            "kind": kind,
            "base": base,
            "not_null": not_null,
            "default": default,
            "collation": (
                None if collation is None else f"{collation_schema}.{collation}"
            ),
            "labels": labels,
        }
        for (
            schema,
            name,
            kind,
            base,
            not_null,
            default,
            collation_schema,
            collation,
            labels,
        ) in _rows(connection, _TYPES)
    ]
    return _sorted(types, "schema", "name")


# A view's _RETURN rule is its definition, which the relation holds.
_RULES = """
SELECT n.nspname::text, c.relname::text, r.rulename::text, r.ev_type::text,
       r.ev_enabled::text, r.is_instead, pg_catalog.pg_get_ruledef(r.oid)
FROM pg_catalog.pg_rewrite r
JOIN pg_catalog.pg_class c ON c.oid = r.ev_class
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%s::text[])
  AND NOT (r.rulename = '_RETURN' AND c.relkind IN ('v', 'm'))
"""


def _rules(connection: psycopg.Connection[Any]) -> list[Document]:
    rules = [
        {
            "table": f"{schema}.{table}",
            "name": name,
            "event": event,
            "enabled": enabled,
            "instead": instead,
            "definition": definition,
        }
        for schema, table, name, event, enabled, instead, definition in _rows(
            connection, _RULES
        )
    ]
    return _sorted(rules, "table", "name")


# Role OID 0 is PUBLIC; the others are named.
_POLICIES = """
SELECT n.nspname::text, c.relname::text, p.polname::text, p.polcmd::text,
       p.polpermissive,
       array(SELECT CASE WHEN role = 0 THEN 'PUBLIC'
                         ELSE pg_catalog.pg_get_userbyid(role)::text END
             FROM unnest(p.polroles) AS role ORDER BY 1),
       pg_catalog.pg_get_expr(p.polqual, p.polrelid),
       pg_catalog.pg_get_expr(p.polwithcheck, p.polrelid)
FROM pg_catalog.pg_policy p
JOIN pg_catalog.pg_class c ON c.oid = p.polrelid
JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
WHERE n.nspname = ANY(%s::text[])
"""


def _policies(connection: psycopg.Connection[Any]) -> list[Document]:
    policies = [
        {
            "table": f"{schema}.{table}",
            "name": name,
            "command": command,
            "permissive": permissive,
            "roles": roles,
            "using": using,
            "with_check": with_check,
        }
        for schema, table, name, command, permissive, roles, using, with_check in (
            _rows(connection, _POLICIES)
        )
    ]
    return _sorted(policies, "table", "name")


_INHERITANCE = """
SELECT pn.nspname::text, p.relname::text, cn.nspname::text, c.relname::text,
       i.inhseqno
FROM pg_catalog.pg_inherits i
JOIN pg_catalog.pg_class p ON p.oid = i.inhparent
JOIN pg_catalog.pg_namespace pn ON pn.oid = p.relnamespace
JOIN pg_catalog.pg_class c ON c.oid = i.inhrelid
JOIN pg_catalog.pg_namespace cn ON cn.oid = c.relnamespace
WHERE pn.nspname = ANY(%s::text[]) OR cn.nspname = ANY(%s::text[])
"""


def _inheritance(connection: psycopg.Connection[Any]) -> list[Document]:
    """Each link with a Cairn table as parent or child, the other side in
    any schema: a partition is a link of this kind too."""
    links = [
        {
            "parent": f"{parent_schema}.{parent}",
            "child": f"{child_schema}.{child}",
            "position": position,
        }
        for parent_schema, parent, child_schema, child, position in (
            connection.execute(_INHERITANCE, (list(SCHEMAS), list(SCHEMAS)))
        )
    ]
    return _sorted(links, "child", "position", "parent")
