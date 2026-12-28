"""The query window on another destination (destinations.py): its tables, and read-only queries.

eyetable's own database is queried by query.py, as a role that can only read. A destination is
reached with its stored login, which loads data and so can write; here a query is held to
reading by other means:

  * it must be one SELECT / WITH / VALUES / TABLE statement that changes nothing (the same test
    as saving a view, authoring.kind_for): no INSERT, UPDATE, DELETE, EXEC, SELECT ... INTO, DDL,
    and no second statement;
  * it runs in a transaction that is always rolled back (read-only too, on Postgres), with a
    timeout, and only `limit` rows are fetched.

A source routed to the destination can be queried by its own name: FROM parts becomes its table
(authoring.rewrite_aliases), as in the query window on eyetable's own database.
"""

from __future__ import annotations

import time
from typing import Any

import sqlalchemy as sa

from eyetable.authoring import kind_for, rewrite_aliases
from eyetable.query import MAX_LIMIT, QueryError, QueryResult, Sink, _message, clean, fetch, first_keyword
from eyetable.store import CoreStore


def _store(store: CoreStore, dest_id: str) -> CoreStore:
    try:
        return store.destination_store(dest_id)
    except ValueError as exc:
        raise QueryError(str(exc)) from None


def aliases(store: CoreStore, dest_id: str) -> dict[str, str]:
    """Source name -> its table, for the single-table sources routed to the destination."""
    from eyetable import targets

    out = {}
    for src in store.list_sources():
        if (src.config or {}).get("destination") == dest_id:
            try:
                refs = targets.tables(src)
            except Exception:
                continue
            if len(refs) == 1:
                out[src.name] = refs[0]
    return out


def schema(store: CoreStore, dest_id: str) -> dict[str, Any]:
    """What the query window lists for a destination: its tables and views (schema.name), with
    their columns, and the sources routed there."""
    ds = _store(store, dest_id)
    try:
        insp = sa.inspect(ds.db)
        sch = ds.data_schema
        tables = []
        for kind, names in (("table", insp.get_table_names(schema=sch)), ("view", insp.get_view_names(schema=sch))):
            for name in sorted(names):
                if ds.is_work_table(name):
                    continue
                cols = insp.get_columns(name, schema=sch)
                tables.append({"table": f"{sch}.{name}" if sch else name, "kind": kind,
                               "columns": [{"name": c["name"], "type": str(c["type"])} for c in cols]})
    except Exception as exc:
        raise QueryError(f"couldn't read {dest_id}'s tables: {_message(exc)}") from None
    routed = aliases(store, dest_id)
    sources = [{"name": n, "type": "", "table": (f"{sch}.{t}" if sch and "." not in t else t)} for n, t in sorted(routed.items())]
    from eyetable import functions

    try:  # its functions too (on SQL Server, each history table's <table>_as_of)
        funcs = functions.listed(ds.db, [sch], path=[], sample_table=functions.history_table(tables))
    except Exception:
        funcs = []
    return {"destination": dest_id, "dialect": ds.db.dialect.name, "schema": sch, "sources": sources, "tables": tables,
            "functions": funcs}


def run(store: CoreStore, dest_id: str, sql: str, limit: int = 1000, timeout_s: float = 30,
        most: int = MAX_LIMIT, sink: Sink | None = None) -> QueryResult:
    sql = clean(sql)
    if not sql:
        raise QueryError("write a query first")
    if kind_for(sql) != "view":
        keyword = first_keyword(sql)
        raise QueryError("only one read-only query can run here: a single SELECT, WITH, VALUES or TABLE statement "
                         "that changes nothing" + (f" (this one starts with {keyword.upper()})" if keyword else ""))
    ds = _store(store, dest_id)
    sql = rewrite_aliases(sql, aliases(store, dest_id), ds.qualified)
    limit = max(1, min(int(limit), most))
    start = time.perf_counter()
    conn = ds.db.connect()
    raw = conn.connection.dbapi_connection
    try:
        dialect = ds.db.dialect.name
        if dialect == "mssql":
            raw.timeout = int(timeout_s)  # pyodbc: the query timeout, in seconds
        cur = raw.cursor()
        if dialect == "postgresql":
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_s * 1000)}")
        cur.execute(sql)
        columns = [d[0] for d in cur.description or []]
        rows = fetch(cur, columns, limit, sink) if columns else []
    except Exception as exc:
        raise QueryError(_message(exc)) from None
    finally:
        try:
            raw.rollback()  # nothing a query did is kept
        except Exception:
            pass
        if ds.db.dialect.name == "mssql":
            try:
                raw.timeout = 0
            except Exception:
                pass
        conn.close()
    elapsed = int((time.perf_counter() - start) * 1000)
    return QueryResult(columns, [list(r) for r in rows[:limit]], len(rows) > limit, elapsed)
