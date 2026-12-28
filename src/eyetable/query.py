"""Ad-hoc, read-only SQL over the data eyetable has ingested.

The query window on the source management page sends SQL here. Because the
API can be public, a query must never change anything:

  * Only one SELECT-style statement runs (SELECT, WITH, VALUES, TABLE). On
    Postgres it runs through a server-side cursor (DECLARE ... CURSOR FOR),
    which accepts exactly one read-only query; SQLite runs one statement.
  * It runs in a read-only transaction that is always rolled back.
  * On Postgres, point EYETABLE_QUERY_DATABASE_URL at a role that can only
    SELECT from the data schema (scripts/setup-postgres.ps1 creates one).
  * A statement timeout stops runaway queries, and only `limit` rows are
    fetched, so a huge table never lands in memory.

Of eyetable's own tables, only the run logs can be read (RUN_LOGS: `eyetable.runs`, one
row per table load, and `eyetable.group_runs`, one per group run); they hold no credentials.
The rest (sources and their settings, sign-ins, uploads) stay out of reach.

Someone who may see only some tables (access.py) is queried for as a role of its own,
EYETABLE_LIMITED_DATABASE_URL, that starts with no rights at all. Before each of their
queries it's given exactly the tables they may see, and what it held for someone else is
taken away, so Postgres itself refuses anything more (LimitedRole). People with different
access take turns; without that role, their queries are refused.

Each file source can be queried by its own name: before the query runs, a
temporary view named after the source (e.g. `parts_list`) is created over its
table (`parts_list__data`). Every table in the data schema is also reachable by
its plain name, since the data schema is the search path.
"""

import logging
import re
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.pool import NullPool

from eyetable.store import CUBE_PREFIX, CoreStore

log = logging.getLogger(__name__)

READ_KEYWORDS = ("select", "with", "values", "table")
# eyetable's own tables the query window may read: the run logs, which hold no secrets
RUN_LOGS = ("runs", "group_runs")
MAX_LIMIT = 10_000

_LEADING_NOISE = re.compile(r"^(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/|\()*", re.S)


class QueryError(Exception):
    pass


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list[Any]]
    truncated: bool  # more rows existed beyond the limit
    elapsed_ms: int


def first_keyword(sql: str) -> str:
    match = re.match(r"[A-Za-z]+", _LEADING_NOISE.sub("", sql, count=1))
    return match.group(0).lower() if match else ""


def clean(sql: str) -> str:
    sql = sql.strip()
    while sql.endswith(";"):
        sql = sql[:-1].rstrip()
    return sql


Sink = Callable[[list[str], list[Any]], None]


def fetch(cur: Any, columns: list[str], limit: int, sink: Sink | None) -> list[Any]:
    """Up to limit + 1 rows; or, with a sink, up to `limit` handed to it in batches."""
    if sink is None:
        return cur.fetchmany(limit + 1)
    sink(columns, [])
    while limit > 0:
        rows = cur.fetchmany(min(5000, limit))
        if not rows:
            break
        sink(columns, rows)
        limit -= len(rows)
    return []


def _message(exc: Exception) -> str:
    text = str(exc).strip() or type(exc).__name__
    return re.sub(r"\n\(Background on this error.*", "", text, flags=re.S)


class LimitedRole:
    """The Postgres role that queries for people who may see only some tables, and what it may read now."""

    def __init__(self, store: CoreStore, url: str, wait_s: float):
        self.store = store
        self.db = sa.create_engine(url, poolclass=NullPool)
        self.role = sa.make_url(url).username
        self.wait_s = wait_s
        self.author = None  # authoring.Author, which owns the saved views and so has to share them
        self._turn = threading.Condition()
        self._waiting: deque[object] = deque()
        self._running = 0
        self._now: frozenset[str] | None = None  # whose access the role has

    @contextmanager
    def reading(self, relations: set[str]):
        """Let the role read exactly these tables and views while the block runs. Queries with the
        same access run together; others wait their turn, first come first served."""
        wanted, me = frozenset(relations), object()
        with self._turn:
            self._waiting.append(me)
            try:
                if not self._turn.wait_for(lambda: self._waiting[0] is me and (not self._running or self._now == wanted),
                                           timeout=self.wait_s):
                    raise QueryError("other queries are still running; try again in a moment")
                self._now = None  # until it's done, nobody may join
                self._share(relations)
                self._now = wanted
                self._running += 1
            finally:
                self._waiting.remove(me)
                self._turn.notify_all()
        try:
            yield
        finally:
            with self._turn:
                self._running -= 1
                self._turn.notify_all()

    def _held(self, conn: sa.Connection) -> list[Any]:
        """Every table and view outside Postgres's own that the role can read any of."""
        return conn.execute(sa.text(
            "SELECT n.nspname AS schema, c.relname AS name, pg_get_userbyid(c.relowner) AS owner "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind IN ('r', 'p', 'v', 'm', 'f') AND n.nspname <> 'information_schema' AND n.nspname !~ '^pg_' "
            "AND has_any_column_privilege(:role, c.oid, 'SELECT')"), {"role": self.role}).all()

    def _share(self, relations: set[str]) -> None:
        q = self.store.db.dialect.identifier_preparer.quote
        wanted = {self.store.split(r) for r in relations}
        views = self.author.schema if self.author else None
        to = q(self.role)
        for attempt in (1, 2):  # a load making tables at the same moment can get in the way once
            try:
                with self.store.db.connect() as conn:
                    unsafe = conn.execute(sa.text(
                        "SELECT r.rolsuper OR r.rolbypassrls OR EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member = r.oid) "
                        "FROM pg_roles r WHERE r.rolname = :role"), {"role": self.role}).scalar()
                    held = {(r.schema, r.name): r.owner for r in self._held(conn)}
                if unsafe is not False:
                    raise QueryError(f"the database role {self.role} has rights of its own, so it can't be used for people "
                                     "who may see only some tables; run scripts/setup-postgres.ps1 as an administrator")
                for db, mine in ((self.store.db, lambda s: s != views), (self.author and self.author.db, lambda s: s == views)):
                    extra = [k for k in held if k not in wanted and mine(k[0])]
                    missing = [k for k in wanted if k not in held and mine(k[0])]
                    if db is None or not (extra or missing):
                        continue
                    with db.begin() as conn:
                        for s, t in extra:
                            conn.execute(sa.text(f"REVOKE ALL ON {q(s)}.{q(t)} FROM {to}"))
                        for s in sorted({s for s, _ in missing}):
                            conn.execute(sa.text(f"GRANT USAGE ON SCHEMA {q(s)} TO {to}"))
                        for s, t in missing:
                            conn.execute(sa.text(f"GRANT SELECT ON {q(s)}.{q(t)} TO {to}"))
                break
            except sa.exc.DBAPIError as exc:
                if attempt == 2:
                    raise QueryError("the tables you may see couldn't be made ready to query; try again in a moment "
                                     f"({_message(exc)})") from None
        with self.store.db.connect() as conn:  # what Postgres says it can read now is what counts
            still = sorted(f"{r.schema}.{r.name}" for r in self._held(conn) if (r.schema, r.name) not in wanted)
        if still:
            log.error("the role %s can still read %s", self.role, ", ".join(still))
            raise QueryError("queries for people who may see only some tables are off: their database role has more rights "
                             "than it should (eyetable's log says which)")


class QueryRunner:
    def __init__(self, store: CoreStore, url: str | None = None, timeout_s: float = 30, limited_url: str | None = None):
        self.store = store
        self.dedicated = bool(url)
        # A fresh connection per query: temp views and session settings never leak.
        self.db = sa.create_engine(url, poolclass=NullPool) if url else store.db
        self.timeout_ms = int(timeout_s * 1000)
        self.reader = sa.make_url(url).username if url else None
        self.limited: LimitedRole | None = None
        if limited_url and store.db.dialect.name == "postgresql":
            if sa.make_url(limited_url).username in (self.reader, store.db.url.username):
                raise ValueError("EYETABLE_LIMITED_DATABASE_URL must use a role of its own")
            self.limited = LimitedRole(store, limited_url, timeout_s + 5)
        self.views_schema: str | None = None  # saved views and procedures (authoring.py): queryable by name too
        if self.reader and store.db.dialect.name == "postgresql":
            store.schema_hooks.append(self.share_schema)  # new schemas (a table's own, archives) can be queried
            self.share_run_logs()

    def share_schema(self, schema: str) -> None:
        """Let the query window's read-only role read a schema's tables, now and later ones."""
        prep = self.store.db.dialect.identifier_preparer
        s, r = prep.quote_schema(schema), prep.quote(self.reader)
        with self.store.db.begin() as conn:
            conn.execute(sa.text(f"GRANT USAGE ON SCHEMA {s} TO {r}"))
            conn.execute(sa.text(f"GRANT SELECT ON ALL TABLES IN SCHEMA {s} TO {r}"))
            conn.execute(sa.text(f"ALTER DEFAULT PRIVILEGES IN SCHEMA {s} GRANT SELECT ON TABLES TO {r}"))

    def share_run_logs(self) -> None:
        """Let the query window's read-only role read the run logs, and nothing else of eyetable's own."""
        prep = self.store.db.dialect.identifier_preparer
        s, r = prep.quote_schema(self.store.meta_schema), prep.quote(self.reader)
        try:
            with self.store.db.begin() as conn:
                conn.execute(sa.text(f"GRANT USAGE ON SCHEMA {s} TO {r}"))
                conn.execute(sa.text(f"GRANT SELECT ON {', '.join(f'{s}.{prep.quote(t)}' for t in RUN_LOGS)} TO {r}"))
        except Exception as exc:  # the page still works; only the run logs can't be queried
            log.warning("could not let %s read the run logs: %s", self.reader, exc)

    def _meta_tables(self) -> set[str]:
        """eyetable's own tables (but the run logs), when they share a schema with the data (SQLite)."""
        if self.store.meta_schema != self.store.data_schema:
            return set()
        return {t.name for t in self.store.metadata.tables.values()} - set(RUN_LOGS)

    def readable(self, tables: set[str]) -> set[str]:
        """What someone who may see these tables can query: they, their <table>_current views, and the
        saved views built on nothing else."""
        insp = sa.inspect(self.store.db)
        names: dict[str | None, tuple[set[str], set[str]]] = {}
        out = set()
        for ref in tables:
            schema, name = self.store.split(ref)
            if schema not in names:
                names[schema] = (set(insp.get_table_names(schema=schema)), set(insp.get_view_names(schema=schema)))
            view = self.store.current_view(ref)
            if name in names[schema][0]:
                out.add(ref)
                if self.store.split(view)[1] in names[schema][1]:
                    out.add(view)
        return out | {f"{self.views_schema}.{v}" for v in self._saved_views(out)}

    def _saved_views(self, readable: set[str]) -> set[str]:
        if not self.views_schema or self.store.db.dialect.name != "postgresql":
            return set()
        with self.store.db.connect() as conn:
            rows = conn.execute(sa.text("""
                WITH RECURSIVE uses(view, rel) AS (
                    SELECT c.oid, d.refobjid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                    JOIN pg_rewrite r ON r.ev_class = c.oid
                    JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid
                         AND d.refclassid = 'pg_class'::regclass AND d.refobjid <> c.oid
                    WHERE n.nspname = :s AND c.relkind = 'v' AND 'security_invoker=true' = ANY(c.reloptions)
                  UNION
                    SELECT u.view, d.refobjid FROM uses u JOIN pg_rewrite r ON r.ev_class = u.rel
                    JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid
                         AND d.refclassid = 'pg_class'::regclass AND d.refobjid <> u.rel
                )
                SELECT v.relname AS view, n.nspname AS schema, c.relname AS name
                FROM uses u JOIN pg_class v ON v.oid = u.view JOIN pg_class c ON c.oid = u.rel
                JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relkind <> 'v'"""), {"s": self.views_schema}).all()
        on: dict[str, set[str]] = {}
        for r in rows:
            on.setdefault(r.view, set()).add(self.store.ref(r.schema, r.name))
        return {view for view, used in on.items() if used <= readable}

    def tables(self) -> list[dict[str, Any]]:
        """Every table in the data schema with its columns, for the query window's sidebar."""
        insp = sa.inspect(self.store.db)
        hidden = self._meta_tables()
        out = []
        for schema in [self.store.data_schema, *self.store.other_schemas()]:
            views = set(insp.get_view_names(schema=schema))
            for name in sorted(insp.get_table_names(schema=schema)):
                if name.endswith("__stg") or name.startswith(("et_reorder_", CUBE_PREFIX)) or name in hidden:
                    continue
                cols = insp.get_columns(name, schema=schema)
                # tables outside the data schema are queried by schema.table
                ref = self.store.ref(schema, name)
                out.append({"table": ref, "columns": [{"name": c["name"], "type": str(c["type"])} for c in cols]})
                view = self.store.current_view(ref)
                if self.store.split(view)[1] in views:  # its <table>_current view, listed right after it
                    vcols = insp.get_columns(self.store.split(view)[1], schema=schema)
                    out.append({"table": view, "view_of": ref,
                                "columns": [{"name": c["name"], "type": str(c["type"])} for c in vcols]})
        meta = self.store.meta_schema
        if meta and meta != self.store.data_schema:  # the run logs, queried as eyetable.runs
            for name in RUN_LOGS:
                cols = insp.get_columns(name, schema=meta)
                out.append({"table": f"{meta}.{name}",
                            "columns": [{"name": c["name"], "type": str(c["type"])} for c in cols]})
        return out

    def run(self, sql: str, limit: int = 1000, aliases: dict[str, str] | None = None,
            only: set[str] | None = None, *, most: int = MAX_LIMIT, timeout_s: float | None = None,
            sink: Sink | None = None) -> QueryResult:
        """`only`: the tables the person may see (access.py); None for someone who sees everything.
        `most` and `timeout_s`: for eyetable's own questions, which may be bigger and slower (cubes.py).
        `sink`: gets the columns and rows a few thousand at a time, up to `most`, instead of the result."""
        sql = clean(sql)
        if not sql:
            raise QueryError("write a query first")
        keyword = first_keyword(sql)
        if keyword not in READ_KEYWORDS:
            raise QueryError(
                "only read-only queries can run here: start with SELECT, WITH, VALUES or TABLE"
                + (f" (this one starts with {keyword.upper()})" if keyword else "")
            )
        limit = max(1, min(int(limit), most))
        aliases = aliases or {}
        if only is None:
            return self._run(self.db, self.dedicated, sql, limit, aliases, timeout_ms=int(timeout_s * 1000) if timeout_s else None, sink=sink)
        only = self.readable(only)
        if self.db.dialect.name == "sqlite":
            return self._run(self.db, self.dedicated, sql, limit, aliases, only, int(timeout_s * 1000) if timeout_s else None, sink)
        if self.limited is None:
            raise QueryError("queries aren't set up yet for people who may see only some tables: an admin sets "
                             "EYETABLE_LIMITED_DATABASE_URL on the eyetable server (see the README)")
        with self.limited.reading(only):
            return self._run(self.limited.db, True, sql, limit, aliases, only, int(timeout_s * 1000) if timeout_s else None, sink)

    def _run(self, db: sa.Engine, dedicated: bool, sql: str, limit: int, aliases: dict[str, str],
             only: set[str] | None = None, timeout_ms: int | None = None, sink: Sink | None = None) -> QueryResult:
        timeout_ms = timeout_ms or self.timeout_ms
        start = time.perf_counter()
        conn = db.connect()
        raw = conn.connection.dbapi_connection
        try:
            if self.db.dialect.name == "postgresql":
                columns, rows = self._postgres(raw, sql, limit, aliases, timeout_ms, sink)
            elif self.db.dialect.name == "sqlite":
                columns, rows = self._sqlite(raw, sql, limit, aliases, only, timeout_ms, sink)
            else:
                raise QueryError(f"queries are not supported on {self.db.dialect.name}")
        except QueryError:
            raise
        except Exception as exc:
            raise QueryError(_message(exc)) from None
        finally:
            try:
                raw.rollback()
            except Exception:
                pass
            if not dedicated:
                conn.invalidate()  # shared pool: drop this connection rather than reuse its session state
            conn.close()
        elapsed = int((time.perf_counter() - start) * 1000)
        return QueryResult(columns, [list(r) for r in rows[:limit]], len(rows) > limit, elapsed)

    def _view_statements(self, aliases: dict[str, str], existing: set[str]) -> list[str]:
        prep = self.db.dialect.identifier_preparer
        return [
            f"CREATE TEMP VIEW {prep.quote(alias)} AS SELECT * FROM {self.store.qualified(table)}"
            for alias, table in sorted(aliases.items())
            if (table in existing or ("." in table and self.store.table_exists(table)))
            and alias not in existing  # never shadow a real table
        ]

    def _postgres(self, raw, sql: str, limit: int, aliases: dict[str, str], timeout_ms: int, sink: Sink | None = None):
        schema = self.store.data_schema
        prep = self.db.dialect.identifier_preparer
        # The reader role defaults to read-only sessions, which would refuse even the
        # temp views below; they are harmless (session-only, over SELECT-only tables).
        raw.read_only = False
        with raw.cursor() as cur:
            cur.execute(f"SET statement_timeout = {timeout_ms}")
            if schema:
                path = [schema] + ([self.views_schema] if self.views_schema else [])
                cur.execute(f"SET search_path TO {', '.join(prep.quote_schema(s) for s in path)}")
            cur.execute("SELECT tablename FROM pg_tables WHERE schemaname = %s", (schema or "public",))
            existing = {r[0] for r in cur.fetchall()}
            for statement in self._view_statements(aliases, existing):
                cur.execute(statement)
        raw.commit()
        raw.read_only = True
        with raw.cursor(name="eyetable_query") as cur:  # DECLARE ... CURSOR FOR <one read-only query>
            cur.execute(sql)
            columns = [d.name for d in cur.description or []]
            rows = fetch(cur, columns, limit, sink)
        return columns, rows

    def _sqlite(self, raw, sql: str, limit: int, aliases: dict[str, str], only: set[str] | None, timeout_ms: int,
                sink: Sink | None = None):
        cur = raw.cursor()
        try:
            existing = {r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            for statement in self._view_statements(aliases, existing):
                cur.execute(statement)
            raw.commit()
            cur.execute("PRAGMA query_only = ON")
            deadline = time.perf_counter() + timeout_ms / 1000
            raw.set_progress_handler(lambda: time.perf_counter() > deadline, 10_000)
            hidden = self._meta_tables() | {t for t in existing if t.startswith(CUBE_PREFIX)}
            if only is not None:  # a view is read through its tables, so refusing those is enough
                hidden = (existing | set(RUN_LOGS) | {"sqlite_master", "sqlite_temp_master", "sqlite_schema",
                                                      "sqlite_temp_schema"}) - only

            def authorizer(action, arg1, arg2, dbname, source):
                # Postgres keeps eyetable's own tables in another schema the reader role
                # cannot see; in SQLite they sit next to the data, so refuse them here.
                if action == sqlite3.SQLITE_READ and arg1 in hidden:
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            raw.set_authorizer(authorizer)
            try:
                cur.execute(sql)
                columns = [d[0] for d in cur.description or []]
                rows = fetch(cur, columns, limit, sink)
            finally:
                raw.set_authorizer(None)
                raw.set_progress_handler(None, 0)
                cur.execute("PRAGMA query_only = OFF")
        finally:
            cur.close()
        return columns, rows
