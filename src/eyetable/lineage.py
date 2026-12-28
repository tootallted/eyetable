"""Where a column comes from: from its source, through each table and view, as indented text to read or copy.

    amount_usd in eyetable_views.big comes from:

    1. erp: Business Central Production (contoso.com), v2.0.salesInvoices, column totalAmount
         -> eyetable_raw.erp_salesinvoices__data, column totalamount (loaded by erp, last on 2026-12-23 22:00 UTC)
              -> eyetable_raw.erp_salesinvoices__data_current, column totalamount (its current rows)
                   -> eyetable_views.big, column amount_usd (view, worked out: SUM(totalamount) * 1.1)

It's worked out from the views' own SQL each time it's asked, so it can't be out of date. It follows the
columns a value is made of; what a view only filters, joins or sorts by isn't part of the value.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
import sqlglot
from sqlglot import exp
from sqlglot.lineage import Node, lineage

from eyetable import modeling
from eyetable.store import META_COLUMNS, HISTORY_COLUMNS, ID_COLUMN, CoreStore

MOST_PATHS = 50
DEEPEST = 30
OWN = {ID_COLUMN, *META_COLUMNS, *HISTORY_COLUMNS}


@dataclass
class Step:
    """A column in one place, and the columns it's made from (`parts`)."""

    place: str
    column: str | None
    note: str = ""
    parts: list["Step"] = field(default_factory=list)

    def text(self) -> str:
        return self.place + (f", column {self.column}" if self.column else "") + (f" ({self.note})" if self.note else "")


class Tracer:
    """Follows columns back through one database. `loads(table)` gives the sources that load a table:
    [{"name", "from", "columns", "last"}]; `names` are other names tables go by (a source's own name)."""

    def __init__(self, store: CoreStore, loads: Callable[[str], list[dict[str, Any]]], names: dict[str, str] | None = None):
        self.store = store
        self.loads = loads
        self.names = {k.lower(): v for k, v in (names or {}).items()}
        self.dialect = modeling.SQLGLOT_DIALECT.get(store.db.dialect.name, store.db.dialect.name)
        self._views: dict[str, str | None] = {}
        self._columns: dict[str, list[str]] = {}

    def real(self, ref: str) -> str:
        return self.names.get(ref.lower(), ref)

    def shown(self, ref: str) -> str:
        schema, name = self.store.split(ref)
        return f"{schema}.{name}" if schema else name

    def columns(self, ref: str) -> list[str]:
        if ref not in self._columns:
            try:
                self._columns[ref] = [c["name"] for c in self.store.columns(ref)]
            except sa.exc.NoSuchTableError:
                self._columns[ref] = []
        return self._columns[ref]

    def view_sql(self, ref: str) -> str | None:
        """A view's SQL, or None for a table."""
        if ref not in self._views:
            schema, name = self.store.split(ref)
            try:
                self._views[ref] = sa.inspect(self.store.db).get_view_definition(name, schema=schema) or None
            except (sa.exc.NoSuchTableError, NotImplementedError):
                self._views[ref] = None
        return self._views[ref]

    def _ref_of(self, table: exp.Table) -> str:
        """The table a view's SQL names, as eyetable refers to it."""
        if table.db:
            return self.store.ref(table.db, table.name)
        return self.real(table.name)

    # -- following ------------------------------------------------------------------

    def column(self, ref: str, column: str, depth: int = 0) -> Step:
        column = next((c for c in self.columns(ref) if c.lower() == column.lower()), column)
        sql = self.view_sql(ref)
        if sql is None:
            return self._loaded(ref, column)
        step = Step(self.shown(ref), column, "view")
        if depth >= DEEPEST:
            step.note = "view; there are too many views on views to follow further"
            return step
        base = self._base_of_current(ref)
        if base:
            step.note = "its current rows"
            step.parts = [self.column(base, column, depth + 1)]
            return step
        try:
            made, found, unknown = self.within(sql, column)
        except Exception as exc:  # SQL this can't read is said, not guessed at
            step.note = f"view; its SQL couldn't be followed: {str(exc).splitlines()[0][:150]}"
            return step
        if made:
            step.note = f"view, worked out: {made}"
        step.parts = [self.column(r, c, depth + 1) for r, c in found] + [Step(u, None) for u in unknown]
        return step

    def _base_of_current(self, ref: str) -> str | None:
        schema, name = self.store.split(ref)
        if not name.endswith("_current"):
            return None
        base = self.store.ref(schema, name[:-len("_current")])
        return base if self.store.current_view(base) == ref and self.view_sql(base) is None and self.columns(base) else None

    def within(self, sql: str, column: str) -> tuple[str, list[tuple[str, str]], list[str]]:
        """In one SELECT: (how the column is worked out, if it isn't just another one; the (table, column)s
        it's made from; whatever else it's made from)."""
        tree = sqlglot.parse_one(sql, read=self.dialect)
        if isinstance(tree, exp.Create):
            tree = tree.expression
        # Every table becomes t0, t1, ... and every name lowercase, so the databases' different rules about
        # schemas, quotes and capitals don't matter; the real names are put back at the end.
        ctes = {c.alias.lower() for c in tree.find_all(exp.CTE)}
        refs: dict[str, str] = {}
        schema: dict[str, dict[str, str]] = {}
        for table in list(tree.find_all(exp.Table)):
            if not table.name or (not table.db and table.name.lower() in ctes):
                continue
            ref, short = self._ref_of(table), f"t{len(refs)}"
            refs[short] = ref
            schema[short] = {c.lower(): "text" for c in self.columns(ref)}
            alias = table.alias or table.name
            table.set("this", exp.to_identifier(short))  # changed in place: joins can hang off a table
            for part in ("db", "catalog"):
                table.set(part, None)
            if not table.alias:
                table.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
        for name in tree.find_all(exp.Identifier):
            name.set("this", name.this.lower())
            name.set("quoted", False)
        node = lineage(column.lower(), tree, schema=schema, dialect=self.dialect)
        found: list[tuple[str, str]] = []
        unknown: list[str] = []
        for leaf in node.walk():
            if leaf.downstream:
                continue
            if isinstance(leaf.expression, exp.Table) and leaf.expression.name in refs:
                ref, name = refs[leaf.expression.name], leaf.name.rpartition(".")[2].strip('"`[]')
                real = next((c for c in self.columns(ref) if c.lower() == name), name)
                if (ref, real) not in found:
                    found.append((ref, real))
            elif isinstance(leaf.expression, (exp.Placeholder, exp.Table)):
                unknown.append(f"{leaf.name}, which couldn't be followed further")
        if not found and not unknown:
            unknown = ["worked out in the view itself, from no table's column"]
        return self._made(node, column), found, unknown

    def _made(self, node: Node, column: str) -> str:
        """The calculation behind a column, or "" when it's just another column."""
        e = node.expression
        e = e.unalias() if isinstance(e, exp.Expression) else None
        while isinstance(e, exp.Paren):
            e = e.this
        if e is None or isinstance(e, (exp.Column, exp.Query, exp.Table)):
            return ""
        e = e.copy()
        for c in e.find_all(exp.Column):
            c.set("table", None)
        for i in e.find_all(exp.Identifier):
            i.set("quoted", False)
        text = " ".join(e.sql(dialect=self.dialect).split())
        return text if len(text) <= 200 else text[:200] + "..."

    def _loaded(self, ref: str, column: str) -> Step:
        """A column of a table: where the sources that load it get it."""
        from eyetable.incremental import source_key

        step = Step(self.shown(ref), column)
        if not self.columns(ref):
            step.note = "not there now"
            return step
        if column not in self.columns(ref):
            step.note = "not a column of it now"
            return step
        loads = self.loads(ref)
        if not loads:
            step.note = "a table no source loads: made by a procedure, or by hand"
            return step
        if column in OWN:
            step.note = "added by eyetable at each load, not from the source"
            return step
        step.note = "loaded by " + " and ".join(f"{s['name']}" + (f", last on {s['last']}" if s["last"] else "") for s in loads)
        for s in loads:
            heading = source_key(s["columns"], column)
            step.parts.append(Step(f"{s['name']}: {s['from']}", heading or column,
                                   "" if heading else "not in the source's columns as last seen: it's kept from earlier loads"))
        return step

    def field(self, name: str, model: dict[str, Any], wanted: str) -> Step:
        """A model's field (`model`: modeling.compile_model's)."""
        found = next((f for f in model["fields"] if f["name"].lower() == wanted.lower()), None)
        if found is None:
            raise LookupError(f"the model {name} has no column {wanted}")
        step = Step(f"model {name}", found["name"])
        refs = {t["alias"].lower(): self.real(t["ref"]) for t in model["tables"]}
        if found["table"]:
            step.parts = [self.column(refs[found["table"].lower()], found["column"])]
            return step
        tree = sqlglot.parse_one(model["flat_sql"], read="postgres")
        made = next(e.unalias() for e in tree.expressions if e.alias == found["name"])
        step.note = "worked out: " + " ".join(made.sql(dialect=self.dialect).split())[:200]
        for c in made.find_all(exp.Column):
            ref = refs.get(c.table.lower()) if c.table else next(
                (r for r in refs.values() if c.name.lower() in {x.lower() for x in self.columns(r)}), None)
            part = self.column(ref, c.name) if ref else Step(c.sql(), None)
            if part not in step.parts:
                step.parts.append(part)
        return step


def paths(step: Step) -> list[list[Step]]:
    """Each way from a beginning to `step`, beginning first."""
    if not step.parts:
        return [[step]]
    out = []
    for part in step.parts:
        out += [[*path, step] for path in paths(part)]
        if len(out) > MOST_PATHS:
            break
    return out[:MOST_PATHS + 1]


def write(step: Step) -> str:
    found = paths(step)
    lines = [f"{step.column} in {step.place} comes from:" if len(found) <= MOST_PATHS
             else f"{step.column} in {step.place} comes from (the first {MOST_PATHS} ways):", ""]
    for n, path in enumerate(found[:MOST_PATHS], 1):
        number = f"{n}. " if len(found) > 1 else ""
        for depth, s in enumerate(path):
            lines.append((number if depth == 0 else " " * len(number) + "    " * (depth - 1) + "  -> ") + s.text())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"
