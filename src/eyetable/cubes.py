"""Fast models: a model's totals, worked out after each load instead of each time someone asks.

For each table of a model, eyetable keeps a small table of its sums, counts, smallest and largest values,
grouped by the columns people slice by. "All invoices" then adds up a few hundred kept rows, not millions
of real ones. It comes to the same answer because:

  * the kept rows are made by the model's own query (modeling.query_sql), which counts a table's row once
    however many rows it was joined to;
  * a table's numbers are only kept by columns that have one value for each of its rows (checked against the
    data at each refresh). An invoice has one customer, so invoice totals by customer can be added up; it has
    several lines with different items, so invoice totals by item can't, and that question goes to the real rows;
  * anything else the kept rows can't answer exactly also goes to the real rows. Those answers are kept too,
    in memory, until the next refresh.

The kept rows are in eyetable's own database, wherever the model's tables are, and out of the query window's
reach. A refresh starts when a source the model uses has loaded and nothing is loading any more; until it's
done, answers are as of the refresh before, and say so.
"""

from __future__ import annotations

import datetime as dt
import decimal
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable
from typing import Any

import sqlalchemy as sa
import sqlglot
from sqlglot import exp

from eyetable import modeling
from eyetable.store import CUBE_PREFIX, CoreStore, UTCDateTime

log = logging.getLogger(__name__)

MOST_ROWS = 50_000  # kept for one table of a model
MOST_VALUES = 5_000  # a column with more different values isn't kept unless it's asked for
MOST_FIELDS = 200  # of one table: the numbers kept
BUILD_TIMEOUT_S = 1800
WAIT_FOR_LOADS_S = 900  # refresh anyway once loads have gone on this long
_PLAIN = re.compile(r"json|xml|bytea|binary|blob|image|array|\[\]|geo|hierarchy|variant|vector|interval|^time\b", re.I)
_WHOLE = re.compile(r"int|serial", re.I)

Run = Callable[[str, str, int, float], Any]  # (sql, destination, limit, seconds) -> query.QueryResult


def groupable(f: dict[str, Any]) -> bool:
    return not _PLAIN.search(f.get("type") or "")


def _usual(f: dict[str, Any]) -> bool:
    """A column people may slice by, without having been told: not a decimal number, which is an amount."""
    return groupable(f) and not f["system"] and not f["hidden"] and (f["kind"] != "number" or bool(_WHOLE.search(f["type"] or "")))


def _col(name: str) -> exp.Column:
    return exp.column(name, quoted=True)


def _text(node: exp.Expression, dialect: str) -> exp.Expression:
    return exp.cast(node, "nvarchar(4000)" if dialect == "mssql" else "text", dialect=modeling.SQLGLOT_DIALECT.get(dialect, dialect))


def _write(tree: exp.Expression, dialect: str) -> str:
    return tree.sql(dialect=modeling.SQLGLOT_DIALECT.get(dialect, dialect))


def _flat(model: dict[str, Any]) -> exp.Expression:
    return exp.alias_(exp.Subquery(this=sqlglot.parse_one(model["flat_sql"], read="postgres")), "m", table=True)


def values_sql(model: dict[str, Any], names: list[str]) -> str:
    """How many different values each of these columns has."""
    q = exp.select(*[exp.alias_(exp.Count(this=exp.Distinct(expressions=[_col(n)])), exp.to_identifier(f"c{i}", quoted=True))
                     for i, n in enumerate(names)]).from_(_flat(model))
    return _write(q, model["dialect"])


def varies_sql(model: dict[str, Any], table: dict[str, Any], names: list[str]) -> str:
    """For each column, 1 if any row of `table` is joined to more than one of its values, else 0."""
    keys = table["key_fields"]
    flags = []
    for i, n in enumerate(names):
        c = _text(_col(n), model["dialect"])
        some = exp.Count(this=_col(n))
        mixed = exp.or_(exp.NEQ(this=exp.Min(this=c), expression=exp.Max(this=c.copy())),
                        exp.and_(exp.GT(this=some, expression=exp.Literal.number(0)),
                                 exp.LT(this=some.copy(), expression=exp.Count(this=exp.Star()))))
        flags.append(exp.alias_(exp.Case(ifs=[exp.If(this=mixed, true=exp.Literal.number(1))], default=exp.Literal.number(0)),
                                exp.to_identifier(f"v{i}", quoted=True)))
    per_row = exp.select(*flags).from_(_flat(model)).group_by(*[_col(k) for k in keys])
    if table["key_kind"] in ("ET_id", "primary key"):  # rows it wasn't joined to at all say nothing about it
        per_row = per_row.where(exp.not_(exp.Is(this=_col(keys[0]), expression=exp.Null())))
    q = exp.select(*[exp.alias_(exp.Max(this=_col(f"v{i}")), exp.to_identifier(f"v{i}", quoted=True)) for i in range(len(names))]) \
        .from_(exp.alias_(exp.Subquery(this=per_row), "k", table=True))
    return _write(q, model["dialect"])


def _type_of(values: list[Any]) -> Any:
    seen = {type(v) for v in values if v is not None}
    if not seen or seen <= {str}:
        return sa.Text()
    if seen == {bool}:
        return sa.Boolean()
    if seen == {int}:
        return sa.BigInteger() if all(v is None or abs(v) < 2**62 for v in values) else sa.Numeric()
    if seen <= {int, decimal.Decimal}:
        return sa.Numeric()
    if seen <= {int, float}:
        return sa.Double()
    if seen == {dt.datetime}:
        return sa.DateTime(timezone=any(v is not None and v.tzinfo for v in values))
    if seen == {dt.date}:
        return sa.Date()
    if seen <= {uuid.UUID, str}:
        return sa.Uuid() if seen == {uuid.UUID} else sa.Text()
    raise ValueError("a column's values are of different kinds")


# -- asking the kept rows --------------------------------------------------------------


def answer(cube: dict[str, Any], dialect: str, dimensions: list[str], measures: list[dict[str, Any]],
           filters: list[dict[str, Any]] | None = None, order: list[dict[str, str]] | None = None,
           limits: list[dict[str, Any]] | None = None, table: Callable[[str], str] = str) -> exp.Expression | None:
    """The question modeling.query_sql would answer from the real rows, asked of the kept ones; None if they
    can't answer it exactly. `cube`: {"fields", "parts", "fold"}, as FastModels keeps it."""
    known = {n.lower(): n for n in cube["fields"]}
    try:
        dims = [known[d.lower()] for d in dimensions]
        asked = [(known[(m.get("field") or "").lower()], (m.get("agg") or "").lower()) for m in measures]
        used = {known[(f.get("field") or "").lower()] for f in filters or []}
        used |= {known[k.lower()] for rule in limits or [] for k in rule}
    except KeyError:
        return None  # query_sql says what's wrong with it
    if not dims and not asked or len(set(dims)) != len(dims):
        return None
    needs = used | set(dims)
    parts = [p for p in cube["parts"] if needs <= set(p["dims"])]
    chosen: list[dict[str, Any]] = []  # the part each measure comes from
    for name, agg in asked:
        if agg == "count_distinct":
            part = next((p for p in parts if name in p["dims"]), None)
        else:
            cells = {"sum", "count"} if agg == "avg" else {agg}
            part = next((p for p in parts if p["table"] == cube["fields"][name]["table"] and cells <= set(p["cells"].get(name, {}))), None)
        if part is None or agg not in modeling.AGGREGATES:
            return None
        chosen.append(part)
    if not asked:
        if not parts:
            return None
        chosen = [min(parts, key=lambda p: p["rows"])]

    db = modeling.SQLGLOT_DIALECT.get(dialect, dialect)
    branches = []
    for part in {id(p): p for p in chosen}.values():
        selects = [exp.alias_(_col(part["dims"][d]), exp.to_identifier(f"g{i}", quoted=True)) for i, d in enumerate(dims)]
        for i, (name, agg) in enumerate(asked):
            for cell in {"sum": ["sum"], "avg": ["sum", "count"], "count_distinct": ["value"]}.get(agg, [agg]):
                src = chosen[i]
                column = src["dims"][name] if cell == "value" else src["cells"][name][cell]
                node = _col(column) if src is part else exp.cast(exp.Null(), src["types"][column], dialect=db)
                selects.append(exp.alias_(node, exp.to_identifier(f"m{i}_{cell}", quoted=True)))
        q = exp.select(*selects).from_(sqlglot.parse_one(f"SELECT 1 FROM {table(part['name'])}", read=db).find(exp.Table).copy())
        where = modeling.conditions(filters, limits, lambda n, p=part: ({**cube["fields"][known[n.lower()]], "name": known[n.lower()]},
                                                                        _col(p["dims"][known[n.lower()]])), cube["fold"])
        branches.append(q.where(*where) if where else q)
    union = branches[0]
    for b in branches[1:]:
        union = exp.union(union, b, distinct=False)

    selects, out = [exp.alias_(_col(f"g{i}"), exp.to_identifier(d, quoted=True)) for i, d in enumerate(dims)], list(dims)
    for i, ((name, agg), m) in enumerate(zip(asked, measures)):
        c = lambda cell: _col(f"m{i}_{cell}")  # noqa: B023, E731
        if agg == "count":
            value: exp.Expression = exp.cast(exp.Coalesce(this=exp.Sum(this=c("count")), expressions=[exp.Literal.number(0)]), "bigint")
        elif agg == "avg":
            value = exp.Div(this=exp.Mul(this=exp.Sum(this=c("sum")), expression=exp.Literal.number("1.0")),
                            expression=exp.Nullif(this=exp.Sum(this=c("count")), expression=exp.Literal.number(0)))
        elif agg == "count_distinct":
            value = exp.Count(this=exp.Distinct(expressions=[c("value")]))
        else:
            value = {"sum": exp.Sum, "min": exp.Min, "max": exp.Max}[agg](this=c(agg))
        out.append(modeling.unused(m.get("as") or f"{agg}_{name}", out))
        selects.append(exp.alias_(value, exp.to_identifier(out[-1], quoted=True)))
    q = exp.select(*selects).from_(exp.alias_(exp.Subquery(this=union), "x", table=True))
    if dims and asked:
        q = q.group_by(*[_col(f"g{i}") for i in range(len(dims))])
    elif dims:
        q = q.distinct()
    return modeling.ordered(q, out, dims, order)


class FastModels:
    """Keeps every model's totals, and answers from them. One thread refreshes, one model at a time."""

    def __init__(self, store: CoreStore, compile_: Callable[[Any], dict[str, Any]], run: Run,
                 sources_of: Callable[[Any], set[str] | None], loading: Callable[[], bool]):
        self.store = store
        self.compile = compile_
        self.run = run
        self.sources_of = sources_of  # the sources a model's tables come from; None if some can't be told
        self.loading = loading
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._building = threading.Lock()
        self._waiting: dict[str, float] = {}
        self._kept: OrderedDict[tuple, Any] = OrderedDict()  # (model, version, sql, limit) -> its answer
        self._lock = threading.Lock()

    # -- answering ---------------------------------------------------------------------

    def cube(self, row: Any) -> dict[str, Any] | None:
        """A model's kept totals, if they're there and made from its SQL as it is now."""
        kept = self.store.get_model_fast(row.name)
        if kept is None or not kept.enabled or not kept.cube or kept.sql != row.sql or kept.destination != row.destination:
            return None
        return {**kept.cube, "built_at": kept.built_at}

    def ask(self, row: Any, tree: Callable[[dict[str, Any], str], exp.Expression | None], limit: int) -> tuple[Any, dt.datetime] | None:
        """(an answer from the kept totals, when they were made), or None. `tree(cube, dialect)` writes the question."""
        cube = self.cube(row)
        if cube is None:
            return None
        dialect = self.store.db.dialect.name
        q = tree(cube, dialect)
        if q is None:
            return None
        from eyetable.query import QueryResult

        start = time.perf_counter()
        try:
            with self.store.db.connect() as conn:
                result = conn.exec_driver_sql(_write(q, dialect).replace("%", "%%") if dialect == "postgresql" else _write(q, dialect))
                columns, rows = list(result.keys()), result.fetchmany(limit + 1)
        except sa.exc.DBAPIError:  # replaced as it was being read, or a value it can't be compared with
            log.info("model %s: its kept totals couldn't answer; asking the real rows", row.name, exc_info=True)
            return None
        return QueryResult(columns, [list(r) for r in rows[:limit]], len(rows) > limit,
                           int((time.perf_counter() - start) * 1000)), cube["built_at"]

    def remembered(self, row: Any, sql: str, limit: int, go: Callable[[], Any]) -> tuple[Any, dt.datetime | None]:
        """An answer from the real rows, kept until the model's next refresh."""
        kept = self.store.get_model_fast(row.name)
        if kept is None or not kept.enabled or kept.built_at is None or kept.sql != row.sql or kept.stale:
            return go(), None
        key = (row.name, kept.built_at, row.destination, sql, limit)
        with self._lock:
            if key in self._kept:
                self._kept.move_to_end(key)
                return self._kept[key], kept.built_at
        result = go()
        self._remember(key, result)
        return result, None

    def _remember(self, key: tuple, result: Any) -> None:
        if len(result.rows) <= 2_000:
            with self._lock:
                self._kept[key] = result
                while len(self._kept) > 200:
                    self._kept.popitem(last=False)

    # -- refreshing --------------------------------------------------------------------

    def build(self, row: Any) -> dict[str, Any]:
        """Work a model's totals out and keep them. What goes wrong is written down, not raised."""
        with self._building:
            start = time.perf_counter()
            sources = self.sources_of(row)
            run_id = self.store.last_good_run(sources)
            self.store.save_model_fast(row.name, sql=row.sql, destination=row.destination, state="working", stale=False)
            made: list[str] = []
            try:
                cube = self._build(row, made)
            except Exception as exc:
                log.warning("model %s: its totals couldn't be worked out: %s", row.name, exc)
                self.store.drop_cube_tables(made)
                self.store.save_model_fast(row.name, state="failed", problem=str(exc)[:1000], built_run=run_id)
                return {"state": "failed", "problem": str(exc)[:1000]}
            now, old = dt.datetime.now(dt.timezone.utc), self.store.get_model_fast(row.name)
            if old is None or self.store.get_model(row.name) is None:  # removed meanwhile
                self.store.drop_cube_tables(made)
                self.store.delete_model_fast(row.name)
                return {"state": "removed"}
            self.store.save_model_fast(row.name, state="ready", problem=None, cube=cube, built_at=now, built_run=run_id,
                                       took_ms=int((time.perf_counter() - start) * 1000))
            self.store.drop_cube_tables(p["name"] for p in (old.cube or {}).get("parts", []))
        self._again(row, now)
        return {"state": "ready"}

    def _again(self, row: Any, now: dt.datetime) -> None:
        """Ask again what was asked of the real rows before, so those answers are ready too."""
        with self._lock:
            before = [k for k in self._kept if k[0] == row.name][-20:]
            for k in [k for k in self._kept if k[0] == row.name]:
                del self._kept[k]
        until = time.perf_counter() + 300
        for _, _, destination, sql, limit in reversed(before):
            if self._stop.is_set() or time.perf_counter() > until:
                return
            try:
                self._remember((row.name, now, destination, sql, limit), self.run(sql, destination, limit, 60))
            except Exception:
                log.info("model %s: an earlier question can't be asked again", row.name, exc_info=True)

    def _build(self, row: Any, made: list[str]) -> dict[str, Any]:
        model = self.compile(row)
        dialect, fields = model["dialect"], {f["name"]: f for f in model["fields"]}
        kept = self.store.get_model_fast(row.name)

        def one(sql: str) -> list[Any]:
            return self.run(sql, row.destination, 1, BUILD_TIMEOUT_S).rows[0]

        lower = {n.lower(): n for n in fields}
        api = row.api_query or {}
        must = [lower[n.lower()] for n in row.limit_by or [] if n.lower() in lower]
        wanted = [lower[n.lower()] for n in [*(kept.keep or []), *(api.get("dimensions") or [])] if n.lower() in lower]
        first = [n for n in dict.fromkeys(must + wanted) if groupable(fields[n])]
        usual = [n for n, f in fields.items() if _usual(f) and n not in first]
        counts: dict[str, int] = {}
        for i in range(0, len(usual), 25):
            counts.update(zip(usual[i:i + 25], one(values_sql(model, usual[i:i + 25]))))
        # text, dates and yes/no first: a whole number may be a quantity
        usual = sorted((n for n in usual if (counts[n] or 0) <= MOST_VALUES), key=lambda n: (fields[n]["kind"] == "number", counts[n] or 0))

        parts, left_out = [], []
        for table in model["tables"]:
            cells = [f for f in model["fields"] if f["table"] == table["alias"] and not f["system"] and not f["hidden"]
                     and groupable(f)][:MOST_FIELDS]
            others = [n for n in first + usual if fields[n]["table"] != table["alias"]]
            varies: set[str] = set()
            for i in range(0, len(others), 25):
                some = others[i:i + 25]
                varies |= {n for n, v in zip(some, one(varies_sql(model, table, some))) if v}
            missing = [n for n in must if n in varies]
            if missing:  # every question from someone with limits needs them, so these totals couldn't be used for one
                left_out.append(f"{table['label']} can't be added up by {', '.join(missing)}, so its numbers are counted from the real rows "
                                "for people with row limits")
            forced, auto = [n for n in first if n not in varies], [n for n in usual if n not in varies]
            measures = []
            for f in cells:
                aggs = ["count"] + (["sum", "min", "max"] if f["kind"] == "number" else ["min", "max"] if f["kind"] == "date" else [])
                measures += [{"field": f["name"], "agg": a, "as": f"{a}|{f['name']}"} for a in aggs]
            while True:
                dims = forced + auto
                if not dims and not measures:
                    break
                sql = modeling.query_sql(model, dialect, dims, measures, unsorted=True)
                result = self.run(sql, row.destination, MOST_ROWS, BUILD_TIMEOUT_S)
                if not result.truncated:
                    parts.append(self._keep(table["alias"], dims, measures, result, made))
                    break
                if not auto:
                    left_out.append(f"{table['label']} has more than {MOST_ROWS:,} combinations of {', '.join(forced)}")
                    if not forced:
                        break
                    forced = forced[:-1]  # the last chosen gives way first
                auto = auto[:len(auto) // 2]
        return {"fields": {n: {k: f[k] for k in ("table", "kind", "type")} for n, f in fields.items()}, "parts": parts,
                "fold": dialect in ("mssql", "mysql"), "left_out": left_out,
                "labels": {t["alias"]: t["label"] for t in model["tables"]}}

    def _keep(self, alias: str, dims: list[str], measures: list[dict[str, str]], result: Any, made: list[str]) -> dict[str, Any]:
        name = f"{CUBE_PREFIX}{uuid.uuid4().hex[:16]}"
        columns = [f"d{i}" for i in range(len(dims))] + [f"m{i}" for i in range(len(measures))]
        types = [_type_of([r[i] for r in result.rows]) for i in range(len(columns))]
        table = sa.Table(name, sa.MetaData(), *[sa.Column(c, t) for c, t in zip(columns, types)], schema=self.store.meta_schema)
        with self.store.db.begin() as conn:
            made.append(name)
            table.create(conn)
            for i in range(0, len(result.rows), 1000):
                conn.execute(sa.insert(table), [dict(zip(columns, r)) for r in result.rows[i:i + 1000]])
            if conn.dialect.name == "postgresql":
                conn.execute(sa.text(f"ANALYZE {self.store.qualified(self.store.ref(self.store.meta_schema, name))}"))
        cells: dict[str, dict[str, str]] = {}
        for i, m in enumerate(measures):
            cells.setdefault(m["field"], {})[m["agg"]] = f"m{i}"
        return {"table": alias, "name": name, "rows": len(result.rows), "dims": {d: f"d{i}" for i, d in enumerate(dims)}, "cells": cells,
                "types": {c: t.compile(dialect=self.store.db.dialect) for c, t in zip(columns, types)}}

    def due(self) -> list[Any]:
        """The models whose totals are missing or out of date."""
        out = []
        rows = self.store.list_models()
        kept = {k.model: k for k in self.store.list_model_fast()}
        for name in kept.keys() - {r.name for r in rows}:
            self.store.delete_model_fast(name)
        for row in rows:
            k = kept.get(row.name)
            if k is not None and not k.enabled:
                continue
            if k is None or k.stale or k.sql != row.sql or k.destination != row.destination or k.state == "working" \
                    or (self.store.last_good_run(self.sources_of(row)) or 0) > (k.built_run or 0):
                out.append(row)
        return out

    def refresh_due(self) -> int:
        due = self.due()
        now = time.monotonic()
        self._waiting = {r.name: self._waiting.get(r.name, now) for r in due}
        busy, done = self.loading(), 0
        for row in due:
            if self._stop.is_set() or (busy and now - self._waiting[row.name] < WAIT_FOR_LOADS_S):
                continue
            self.build(row)
            self._waiting.pop(row.name, None)
            done += 1
        return done

    def start(self, interval: float = 5) -> None:
        if self._thread:
            return

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.refresh_due()
                except Exception:
                    log.exception("refreshing the models' totals failed")

        self._thread = threading.Thread(target=loop, name="eyetable-models", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
