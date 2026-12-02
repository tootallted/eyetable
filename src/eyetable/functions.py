"""The functions the query window lists beside tables, views and procedures.

On eyetable's own Postgres database: the functions in the data schema and the views schema, such
as as_of (authoring.py), which a query can call by their plain names (both are on its search path).
On a SQL Server destination: the functions in its schema, such as each history table's
<table>_as_of. Each comes with its arguments, what it returns, and an example to run, so a click
in the query window puts a working call in the editor.
"""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

import sqlalchemy as sa

from eyetable.store import ACTIVE_COLUMN


def _placeholder(name: str, type_: str, sample_table: str | None, today: str, mssql: bool) -> str:
    """A value for an argument in the example: a typed NULL for a table, today for a time."""
    t = type_.lower()
    if t in ("anyelement", "anycompatible", "record", "anyrecord"):
        return f"NULL::{sample_table or 'table_name'}"
    if any(w in t for w in ("timestamp", "date", "time")):
        return f"'{today}'"
    if any(w in t for w in ("int", "numeric", "decimal", "real", "double", "float", "money", "bit")):
        return "0"
    if any(w in t for w in ("char", "text", "string")):
        return "''"
    return (name.lstrip("@") or "value") if not mssql else "NULL"


def _split_args(identity: str) -> list[tuple[str, str]]:
    """pg_get_function_identity_arguments → [(name, type)] (unnamed arguments get '')."""
    out = []
    for part in [p.strip() for p in identity.split(",") if p.strip()]:
        part = re.sub(r"^(IN|OUT|INOUT|VARIADIC)\s+", "", part, flags=re.I)
        bits = part.split(None, 1)
        # "name type" (the type may be several words: timestamp without time zone), or just "type"
        if len(bits) == 2 and not re.match(r"^(double|character|bit|timestamp|time)$", bits[0], re.I):
            out.append((bits[0].strip('"'), bits[1]))
        else:
            out.append(("", part))
    return out


def _postgres(conn, schemas: list[str], path: list[str], sample_table: str | None, today: str) -> list[dict[str, Any]]:
    rows = conn.execute(sa.text("""
        SELECT n.nspname AS schema, p.proname AS name,
               pg_get_function_identity_arguments(p.oid) AS identity,
               pg_get_function_arguments(p.oid) AS args,
               pg_get_function_result(p.oid) AS result,
               p.proretset AS returns_set, obj_description(p.oid, 'pg_proc') AS comment
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE n.nspname = ANY(:schemas) AND p.prokind = 'f'
          AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
        ORDER BY p.proname, n.nspname"""), {"schemas": schemas}).mappings().all()
    out = []
    for r in rows:
        ref = r["name"] if r["schema"] in path else f"{r['schema']}.{r['name']}"
        args = _split_args(r["identity"] or "")
        call = f"{ref}({', '.join(_placeholder(n, t, sample_table, today, False) for n, t in args)})"
        table_valued = bool(r["returns_set"]) or (r["result"] or "").upper().startswith("TABLE(")
        out.append({"name": r["name"], "schema": r["schema"], "ref": ref, "kind": "function",
                    "args": r["args"] or "", "returns": r["result"] or "", "table_valued": table_valued,
                    "comment": r["comment"], "call": call,
                    "example": f"SELECT * FROM {call};" if table_valued else f"SELECT {call};",
                    "columns": [{"name": n or f"argument {i + 1}", "type": t} for i, (n, t) in enumerate(args)]})
    return out


def _mssql(conn, schemas: list[str], today: str) -> list[dict[str, Any]]:
    objs = conn.execute(sa.text("""
        SELECT s.name AS [schema], o.name AS name, o.type AS type, o.object_id AS id
        FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id
        WHERE o.type IN ('FN', 'IF', 'TF') AND o.is_ms_shipped = 0
        ORDER BY o.name, s.name"""), {}).mappings().all()
    out = []
    for o in objs:
        if schemas and o["schema"] not in schemas:
            continue
        params = conn.execute(sa.text("""
            SELECT p.name AS name, TYPE_NAME(p.user_type_id) AS type FROM sys.parameters p
            WHERE p.object_id = :id AND p.parameter_id > 0 ORDER BY p.parameter_id"""), {"id": o["id"]}).mappings().all()
        ref = f"{o['schema']}.{o['name']}"
        table_valued = o["type"] in ("IF", "TF")
        call = f"{ref}({', '.join(_placeholder(p['name'], p['type'], None, today, True) for p in params)})"
        cols = []
        if table_valued:
            cols = [{"name": c["name"], "type": c["type"]} for c in conn.execute(sa.text("""
                SELECT c.name AS name, TYPE_NAME(c.user_type_id) AS type FROM sys.columns c
                WHERE c.object_id = :id ORDER BY c.column_id"""), {"id": o["id"]}).mappings().all()]
        out.append({"name": o["name"], "schema": o["schema"], "ref": ref, "kind": "function",
                    "args": ", ".join(f"{p['name']} {p['type']}" for p in params),
                    "returns": "table" if table_valued else "a value", "table_valued": table_valued,
                    "comment": None, "call": call,
                    "example": f"SELECT * FROM {call};" if table_valued else f"SELECT {call};",
                    "columns": cols or [{"name": p["name"], "type": p["type"]} for p in params]})
    return out


def listed(db: sa.Engine, schemas: list[str | None], path: list[str | None] | None = None,
           sample_table: str | None = None, today: dt.date | None = None) -> list[dict[str, Any]]:
    """The functions in these schemas, for the query window. `path`: schemas a query can leave
    off a function's name. `sample_table`: a history table for as_of's example."""
    dialect = db.dialect.name
    wanted = [s for s in schemas if s]
    day = (today or dt.date.today()).isoformat()
    if dialect not in ("postgresql", "mssql") or (dialect == "postgresql" and not wanted):
        return []
    with db.connect() as conn:
        if dialect == "postgresql":
            return _postgres(conn, wanted, [s for s in (path or []) if s], sample_table, day)
        return _mssql(conn, wanted, day)


def history_table(tables: list[dict[str, Any]]) -> str | None:
    """The first history table (one with ET_isCurrent) in a query window table list, for examples."""
    for t in tables:
        if not t.get("view_of") and t.get("kind", "table") == "table" and any(c["name"] == ACTIVE_COLUMN for c in t["columns"]):
            return t["table"]
    return None
