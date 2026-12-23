"""Models: joined tables saved from the query window, for a visualization to query a few columns
at a time.

A model is written like a view:

    SELECT * FROM InvoiceHeader h
    LEFT OUTER JOIN InvoiceLine l ON l.InvNumber = h.InvNumber

  * Its columns are named <table>_<column> (InvoiceHeader_TotalAmount, InvoiceLine_LineAmount), so
    no two clash. A column given its own alias (AS name) keeps it.
  * Each table gets a row identity: its ET_id (every table eyetable loads has one), else its chosen
    natural key, else its primary key, else all its columns.
  * Aggregates count each row of a table once. Joining a header to its lines repeats the header on
    every line (the fan-out); a model query numbers the copies of each header row within a group
    (ROW_NUMBER() OVER (PARTITION BY the group, the header's row identity)) and adds up only the
    first. So SUM(InvoiceHeader_TotalAmount) by invoice is 10000, 5000, 1000, not 30000, 10000, 1000,
    and over everything 16000. MIN, MAX and COUNT DISTINCT need no such care.

The model's SQL is kept as written and compiled again whenever it's used, so new columns show up.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

import sqlglot
from sqlglot import exp

from eyetable.store import ID_COLUMN

NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
AGGREGATES = ("sum", "avg", "count", "count_distinct", "min", "max")
DEDUPED = {"sum", "avg", "count"}  # these would count a repeated row more than once
OPERATORS = ("=", "!=", ">", ">=", "<", "<=", "in", "like", "is null", "is not null")
SQLGLOT_DIALECT = {"postgresql": "postgres", "mssql": "tsql", "sqlite": "sqlite", "mysql": "mysql"}
SYSTEM = re.compile(r"^ET_", re.I)
# a number that names something rather than measuring it: customer_id, InvoiceNo, year
LABEL_NUMBER = re.compile(r"(^|_)(id|key|code|no|num|nbr|number|year|month|quarter|week|day|zip)$|[a-z](Id|ID|Key|Code|No|Num|Number|Year|Month)$", re.I)


class ModelError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class Table:
    alias: str  # as the SQL names it (h), or its name when it has no alias
    ref: str  # as written (InvoiceHeader, eyetable_raw.parts__data)
    label: str  # the prefix of its fields (InvoiceHeader)
    columns: list[dict[str, str]] = field(default_factory=list)
    row_key: list[str] = field(default_factory=list)  # its columns that tell one row from another
    key_kind: str = ""


def kind_of(type_name: str) -> str:
    t = (type_name or "").lower()
    if any(w in t for w in ("int", "numeric", "decimal", "real", "double", "float", "money", "number")) and "interval" not in t:
        return "number"
    if any(w in t for w in ("date", "time")):
        return "date"
    if "bool" in t or t == "bit":
        return "boolean"
    return "text"


def _parse(sql: str, dialect: str) -> exp.Select:
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql:
        raise ModelError("write the model's query first: SELECT * FROM a table, with its joins")
    try:
        trees = sqlglot.parse(sql, read=SQLGLOT_DIALECT.get(dialect, dialect))
    except sqlglot.errors.ParseError as exc:
        raise ModelError(f"the model's SQL couldn't be read: {str(exc).splitlines()[0]}") from None
    trees = [t for t in trees if t is not None]
    if len(trees) != 1 or not isinstance(trees[0], exp.Select):
        raise ModelError("a model is one SELECT ... FROM ... JOIN ... statement")
    tree = trees[0]
    for part, word in (("group", "GROUP BY"), ("having", "HAVING"), ("distinct", "DISTINCT"), ("limit", "LIMIT"),
                       ("offset", "OFFSET"), ("with", "WITH"), ("order", "ORDER BY")):
        if tree.args.get(part):
            raise ModelError(f"a model is the joined rows themselves, without {word}: a visualization groups, "
                             "aggregates and sorts when it queries the model")
    if tree.args.get("top"):
        raise ModelError("a model is the joined rows themselves, without TOP")
    if not (tree.args.get("from_") or tree.args.get("from")):
        raise ModelError("a model needs a FROM table")
    return tree


def _tables(tree: exp.Select) -> list[tuple[exp.Table, str, str]]:
    """(node, alias, ref) of the FROM table and each joined one, in order."""
    nodes = [(tree.args.get("from_") or tree.args.get("from")).this] + [j.this for j in tree.args.get("joins") or []]
    out = []
    for node in nodes:
        if not isinstance(node, exp.Table):
            raise ModelError("a model joins tables and views by name; put a subquery in a view of its own first")
        ref = ".".join(p for p in (node.catalog, node.db, node.name) if p)
        out.append((node, node.alias_or_name, ref))
    return out


def table_refs(sql: str, dialect: str) -> set[str]:
    """Every table the model's SQL names, also inside its calculations and conditions."""
    return {".".join(p for p in (t.catalog, t.db, t.name) if p) for t in _parse(sql, dialect).find_all(exp.Table)}


def compile_model(sql: str, dialect: str, columns_of: Callable[[str], list[dict[str, Any]]],
                  key_of: Callable[[str, list[str]], tuple[list[str], str]]) -> dict[str, Any]:
    """The model's tables, its fields (named <table>_<column>) and its flat SQL: one row per joined row."""
    tree = _parse(sql, dialect)
    found = _tables(tree)
    names = [ref.split(".")[-1] for _, _, ref in found]
    tables: list[Table] = []
    seen_alias: set[str] = set()
    for (node, alias, ref), name in zip(found, names):
        if alias.lower() in seen_alias:
            raise ModelError(f"two tables are both called {alias}; give each its own alias")
        seen_alias.add(alias.lower())
        label = name if names.count(name) == 1 else alias  # the same table twice: tell them apart by alias
        try:
            cols = columns_of(ref)
        except ModelError:
            raise
        except Exception as exc:
            raise ModelError(f"the model's table {ref} couldn't be read: {exc}") from None
        if not cols:
            raise ModelError(f"there's no table or view named {ref} to build the model on", 404)
        t = Table(alias, ref, label, cols)
        t.row_key, t.key_kind = key_of(ref, [c["name"] for c in cols])
        tables.append(t)
    by_alias = {t.alias.lower(): t for t in tables}

    fields: list[dict[str, Any]] = []
    used: set[str] = set()

    def add(t: Table | None, column: str | None, name: str, type_: str, node: exp.Expression | None = None,
            hidden: bool = False) -> None:
        base, n = name, 2
        while name.lower() in used:
            name, n = f"{base}_{n}", n + 1
        used.add(name.lower())
        fields.append({"name": name, "table": t.alias if t else None, "table_label": t.label if t else None,
                       "column": column, "type": type_, "kind": kind_of(type_),
                       "system": bool(column and SYSTEM.match(column)), "hidden": hidden,
                       "_node": node if node is not None else exp.column(column, table=t.alias, quoted=True)})

    def table_of(col: exp.Column) -> Table:
        if col.table:
            t = by_alias.get(col.table.lower())
            if t is None:
                raise ModelError(f"{col.sql()} names a table that isn't in the model's FROM or JOINs")
            return t
        having = [t for t in tables if any(c["name"].lower() == col.name.lower() for c in t.columns)]
        if len(having) != 1:
            raise ModelError(f"{col.name} is in {'none' if not having else 'more than one'} of the model's tables; "
                             "write it as table.column")
        return having[0]

    def real_name(t: Table, column: str) -> tuple[str, str]:
        for c in t.columns:
            if c["name"].lower() == column.lower():
                return c["name"], str(c.get("type", ""))
        raise ModelError(f"{t.ref} has no column {column}")

    for e in tree.expressions:
        if isinstance(e, exp.Star):
            for t in tables:
                for c in t.columns:
                    add(t, c["name"], f"{t.label}_{c['name']}", str(c.get("type", "")))
        elif isinstance(e, exp.Column) and isinstance(e.this, exp.Star):
            t = table_of(e)
            for c in t.columns:
                add(t, c["name"], f"{t.label}_{c['name']}", str(c.get("type", "")))
        elif isinstance(e, exp.Column):
            t = table_of(e)
            column, type_ = real_name(t, e.name)
            add(t, column, f"{t.label}_{column}", type_)
        elif isinstance(e, exp.Alias) and isinstance(e.this, exp.Column) and not isinstance(e.this.this, exp.Star):
            t = table_of(e.this)
            column, type_ = real_name(t, e.this.name)
            add(t, column, e.alias, type_)
        elif isinstance(e, exp.Alias):  # a calculation: a field of its own, belonging to no one table
            add(None, None, e.alias, "", e.this)
        else:
            raise ModelError(f"give {e.sql()} a name with AS, so the model has a column for it")

    # each table's row identity travels along, hidden if the SQL didn't ask for it
    for t in tables:
        for k in t.row_key:
            if not any(f["table"] == t.alias and f["column"] == k for f in fields):
                add(t, k, f"{t.label}_{k}", next((str(c.get("type", "")) for c in t.columns if c["name"] == k), ""), hidden=True)

    joined: set[tuple[str, str]] = set()  # the columns the tables are joined on, which are never amounts
    for j in tree.args.get("joins") or []:
        for c in (j.args.get("on") or exp.Null()).find_all(exp.Column):
            owner = by_alias.get(c.table.lower()) if c.table else None
            joined |= {((owner or t).alias, c.name.lower()) for t in ([owner] if owner else tables)}
        for c in j.args.get("using") or []:
            joined |= {(t.alias, c.name.lower()) for t in tables}
    row_keys = {(t.alias, k.lower()) for t in tables for k in t.row_key}
    for f in fields:
        here = (f["table"], (f["column"] or "").lower())
        f["amount"] = bool(f["table"]) and f["kind"] == "number" and here not in joined and here not in row_keys \
            and not LABEL_NUMBER.search(f["column"])

    flat = tree.copy()
    flat.set("expressions", [exp.alias_(f["_node"].copy(), exp.to_identifier(f["name"], quoted=True)) for f in fields])
    out_fields = [{k: v for k, v in f.items() if k != "_node"} for f in fields]
    keys = {t.alias: [next(f["name"] for f in out_fields if f["table"] == t.alias and f["column"] == k) for k in t.row_key]
            for t in tables}
    return {
        "tables": [{"alias": t.alias, "ref": t.ref, "label": t.label, "row_key": t.row_key, "key_kind": t.key_kind,
                    "key_fields": keys[t.alias]} for t in tables],
        "fields": out_fields,
        "flat_sql": flat.sql(dialect="postgres"),  # kept neutral; query_sql writes it in the database's own SQL
    }


def _lit(value: Any) -> exp.Expression:
    if isinstance(value, bool):
        return exp.Boolean(this=value)
    if isinstance(value, (int, float)):
        return exp.Literal.number(value)
    return exp.Literal.string(str(value))


def unused(name: str, taken: list[str]) -> str:
    """`name`, or name_2, name_3... if it's taken."""
    base, n, lower = name, 2, {t.lower() for t in taken}
    while name.lower() in lower:
        name, n = f"{base}_{n}", n + 1
    return name


def ordered(tree: exp.Select, columns: list[str], dims: list[str], order: list[dict[str, str]] | None) -> exp.Select:
    """A result sorted by its own columns: as asked, else by what it's grouped by."""
    if order:
        valid = {n.lower(): n for n in columns}
        ords = []
        for o in order:
            name = o.get("field") or ""
            if name.lower() not in valid:
                raise ModelError(f"sort by one of the result's columns, not {name}")
            ords.append(exp.Ordered(this=exp.column(valid[name.lower()], quoted=True), desc=(o.get("dir") or "").lower() == "desc"))
        return tree.order_by(*ords)
    return tree.order_by(*[exp.column(d, quoted=True) for d in dims]) if dims else tree


def _in(c: exp.Expression, values: list[Any], lit: Callable[[Any], exp.Expression]) -> exp.Expression:
    """Whether c is one of the values, a None among them meaning blank."""
    some = [v for v in values if v is not None]
    tests: list[exp.Expression] = [exp.In(this=c, expressions=[lit(v) for v in some])] if some else []
    if len(some) != len(values):
        tests.append(exp.Is(this=c.copy(), expression=exp.Null()))
    return exp.paren(exp.or_(*tests)) if tests else exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(0))


def conditions(filters: list[dict[str, Any]] | None, limits: list[dict[str, Any]] | None,
               column: Callable[[str], tuple[dict[str, Any], exp.Expression]], fold: bool = False) -> list[exp.Expression]:
    """What a row must meet: every filter ({field, op, value}), and one of the person's `limits` ({field: the
    values they see, or None for all}; None: no limits; an empty list: they see nothing). `column(name)` gives
    the field and what to test. `fold`: capitals don't matter, as in the database the values came from."""
    where = []
    for flt in filters or []:
        f, c = column(flt.get("field") or "")
        op = (flt.get("op") or "=").lower()
        if op not in OPERATORS:
            raise ModelError(f"a filter's operator is one of {', '.join(OPERATORS)}")
        value = flt.get("value")
        lit = _lit
        if fold and f["kind"] == "text" and op not in ("is null", "is not null"):
            c, lit = exp.Lower(this=c), lambda v: _lit(v.lower() if isinstance(v, str) else v)
        if op == "is null":
            where.append(exp.Is(this=c, expression=exp.Null()))
        elif op == "is not null":
            where.append(exp.not_(exp.Is(this=c, expression=exp.Null())))
        elif op == "in":
            values = value if isinstance(value, list) else [v.strip() for v in str(value or "").split(",") if v.strip()]
            if not values:
                raise ModelError(f"give the values {f['name']} may be in")
            where.append(_in(c, values, lit))
        elif op == "like":
            where.append(exp.Like(this=c, expression=lit(value)))
        else:
            node = {"=": exp.EQ, "!=": exp.NEQ, ">": exp.GT, ">=": exp.GTE, "<": exp.LT, "<=": exp.LTE}[op]
            where.append(node(this=c, expression=lit(value)))
    if limits is not None:
        rules = []
        for rule in limits:
            tests = []
            for name, values in rule.items():
                f, c = column(name)
                if values is None:
                    continue
                folding = fold and f["kind"] == "text"
                tests.append(_in(exp.Lower(this=c) if folding else c, values,
                                 (lambda v: _lit(v.lower() if isinstance(v, str) else v)) if folding else _lit))
            if not tests:  # everything
                rules = None
                break
            rules.append(exp.paren(exp.and_(*tests)))
        if rules is not None:
            where.append(exp.paren(exp.or_(*rules)) if rules else exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(0)))
    return where


def query_sql(model: dict[str, Any], dialect: str, dimensions: list[str], measures: list[dict[str, str]],
              filters: list[dict[str, Any]] | None = None, order: list[dict[str, str]] | None = None,
              limits: list[dict[str, Any]] | None = None, unsorted: bool = False) -> str:
    """SQL for a few of the model's columns: grouped by `dimensions`, with `measures` ({field, agg})
    that count each table's row once, after `filters` ({field, op, value}) and the person's `limits`."""
    fields = {f["name"].lower(): f for f in model["fields"]}
    keys = {t["alias"]: t["key_fields"] for t in model["tables"]}

    def field_of(name: str | None) -> dict[str, Any]:
        f = fields.get((name or "").lower())
        if f is None:
            raise ModelError(f"the model has no column {name}")
        return f

    def col(name: str) -> exp.Column:
        return exp.column(name, quoted=True)

    dims = [field_of(d)["name"] for d in dimensions]
    if len({d.lower() for d in dims}) != len(dims):
        raise ModelError("a column is grouped by twice")
    if not dims and not measures:
        raise ModelError("pick at least one column to group by or to aggregate")

    # the filters, on the joined rows before anything is counted
    where = conditions(filters, limits, lambda name: (lambda f: (f, col(f["name"])))(field_of(name)))

    # one row number per table whose rows a measure must count once
    numbered: dict[str, str] = {}
    selects: list[exp.Expression] = [col(d) for d in dims]
    out_names = [d for d in dims]
    for m in measures:
        agg = (m.get("agg") or "").lower()
        if agg not in AGGREGATES:
            raise ModelError(f"an aggregate is one of {', '.join(AGGREGATES)}")
        f = field_of(m.get("field"))
        c = col(f["name"])
        if agg in DEDUPED and f["table"] is not None:
            rn = numbered.setdefault(f["table"], f"__rn_{len(numbered)}")
            c = exp.Case(ifs=[exp.If(this=exp.EQ(this=col(rn), expression=exp.Literal.number(1)), true=c)])
        if dialect == "mssql" and agg in ("sum", "avg") and re.search(r"int", f["type"] or "", re.I):
            c = exp.cast(c, "decimal(38, 0)")  # its SUM of an INT overflows, and its AVG drops the decimals
        if agg == "count_distinct":
            value = exp.Count(this=exp.Distinct(expressions=[col(f["name"])]))
        else:
            value = {"sum": exp.Sum, "avg": exp.Avg, "count": exp.Count, "min": exp.Min, "max": exp.Max}[agg](this=c)
        name = unused(m.get("as") or f"{agg}_{f['name']}", out_names)
        out_names.append(name)
        selects.append(exp.alias_(value, exp.to_identifier(name, quoted=True)))

    flat = sqlglot.parse_one(model["flat_sql"], read="postgres")
    inner = exp.select(exp.Star()).from_(exp.alias_(exp.Subquery(this=flat), "m", table=True))
    for table, rn in numbered.items():
        names = list(dict.fromkeys([d for d in dims] + keys[table]))  # the group, then the table's row identity
        part = [col(n) for n in names]
        window = exp.Window(this=exp.RowNumber(), partition_by=part,
                            order=exp.Order(expressions=[exp.Ordered(this=col(keys[table][0]))]))
        inner = inner.select(exp.alias_(window, exp.to_identifier(rn, quoted=True)))
    if where:
        inner = inner.where(exp.and_(*where))
    outer = exp.select(*selects).from_(exp.alias_(exp.Subquery(this=inner), "x", table=True))
    if dims and measures:
        outer = outer.group_by(*[col(d) for d in dims])
    elif dims:
        outer = outer.distinct()
    if not unsorted:
        outer = ordered(outer, out_names, dims, order)
    return outer.sql(dialect=SQLGLOT_DIALECT.get(dialect, dialect))


PAGE_SIZE = 50


def query_page_sql(model: dict[str, Any], dialect: str, dimensions: list[str], measures: list[dict[str, str]],
                   page: int, size: int = PAGE_SIZE) -> str:
    return page_of(sqlglot.parse_one(query_sql(model, "postgres", dimensions, measures), read="postgres"), page, size) \
        .sql(dialect=SQLGLOT_DIALECT.get(dialect, dialect))


def page_of(tree: exp.Select, page: int, size: int = PAGE_SIZE) -> exp.Select:
    """One page of a grouped, aggregated result (query_sql), in a fixed order (its columns, grouped ones
    first), and one row more than a page, to tell whether another follows. The rows are numbered and a
    slice of the numbers taken: the same SQL on every database (no OFFSET ... FETCH, which SQL Server's
    read-only check would take for a cursor's FETCH)."""
    tree = tree.copy()
    tree.set("order", None)
    cols = list(tree.named_selects)
    n = exp.column("__row", quoted=True)
    window = exp.Window(this=exp.RowNumber(),
                        order=exp.Order(expressions=[exp.Ordered(this=exp.column(c, quoted=True)) for c in cols]))
    numbered = (exp.select(*[exp.column(c, quoted=True) for c in cols], exp.alias_(window, exp.to_identifier("__row", quoted=True)))
                .from_(exp.alias_(exp.Subquery(this=tree), "q", table=True)))
    first = (max(1, page) - 1) * size
    return (exp.select(*[exp.column(c, quoted=True) for c in cols])
         .from_(exp.alias_(exp.Subquery(this=numbered), "p", table=True))
         .where(exp.and_(exp.GT(this=n, expression=exp.Literal.number(first)),
                         exp.LTE(this=n, expression=exp.Literal.number(first + size + 1))))
         .order_by(n))


def export_sql(model: dict[str, Any], dialect: str, columns: list[str], where: exp.Expression | None = None,
               limits: list[dict[str, Any]] | None = None, order: list[tuple[str, bool]] | None = None, steady: bool = False,
               whole: list[str] | None = None) -> str:
    """The model's rows, for something that will add them up itself: a table's amounts are on the first of its
    row's copies and blank on the others, so adding them up counts each once. `steady`: always in the same order.
    `whole`: columns to leave on every copy."""
    fields = {f["name"]: f for f in model["fields"]}
    keys = {t["alias"]: t["key_fields"] for t in model["tables"]}
    q = lambda n: exp.column(n, quoted=True)  # noqa: E731
    keep = {n.lower() for n in whole or []}
    numbered: dict[str, str] = {}
    selects = []
    for n in columns:
        f = fields[n]
        if f["amount"] and len(keys) > 1 and n.lower() not in keep:
            rn = numbered.setdefault(f["table"], f"__rn_{len(numbered)}")
            selects.append(exp.alias_(exp.Case(ifs=[exp.If(this=exp.EQ(this=q(rn), expression=exp.Literal.number(1)), true=q(n))]),
                                      exp.to_identifier(n, quoted=True)))
        else:
            selects.append(q(n))
    every_key = [k for t in keys for k in keys[t]]
    inner = exp.select(exp.Star()).from_(exp.alias_(exp.Subquery(this=sqlglot.parse_one(model["flat_sql"], read="postgres")), "m", table=True))
    for table, rn in numbered.items():
        # which copy keeps the amounts is always the same one, so two reads of the feed agree
        others = [k for k in every_key if k not in keys[table]] or keys[table]
        inner = inner.select(exp.alias_(exp.Window(this=exp.RowNumber(), partition_by=[q(k) for k in keys[table]],
                                                   order=exp.Order(expressions=[exp.Ordered(this=q(k)) for k in others])),
                                        exp.to_identifier(rn, quoted=True)))
    tests = conditions(None, limits, lambda name: next((f, q(f["name"])) for f in model["fields"] if f["name"].lower() == name.lower())) \
        if limits is not None else []
    if where is not None:
        tests.append(where)
    if tests:
        inner = inner.where(exp.and_(*tests))
    out = exp.select(*selects).from_(exp.alias_(exp.Subquery(this=inner), "x", table=True))
    if order or steady:
        out = out.order_by(*[exp.Ordered(this=q(n), desc=down) for n, down in order or []],
                           *[exp.Ordered(this=q(k)) for k in every_key if steady])
    return out.sql(dialect=SQLGLOT_DIALECT.get(dialect, dialect))


def rows_sql(model: dict[str, Any], dialect: str) -> str:
    """The model's joined rows, every column (what a view of it would show)."""
    return sqlglot.parse_one(model["flat_sql"], read="postgres").sql(dialect=SQLGLOT_DIALECT.get(dialect, dialect))


def row_identity(columns: list[str], natural: list[str] | None, primary: list[str] | None) -> tuple[list[str], str]:
    """A table's row identity: ET_id, else its natural key, else its primary key, else all its columns."""
    lower = {c.lower(): c for c in columns}
    if ID_COLUMN.lower() in lower:
        return [lower[ID_COLUMN.lower()]], "ET_id"
    for kind, cols in (("natural key", natural), ("primary key", primary)):
        if cols and all(c.lower() in lower for c in cols):
            return [lower[c.lower()] for c in cols], kind
    return list(columns), "all columns"
