"""Models and tables as an OData 4 feed, which Power BI and Excel read without anything to install.

A feed is rows, and Power BI adds them up itself, so a model's joined rows would bring the double counting
back: an invoice's total, repeated on its five lines, sums to five times itself. So in a model's feed an amount
stays on the first row of its own table's row and is blank on the repeats (modeling.export_sql). SUM, AVERAGE
and COUNT of it in Power BI then come out right.

What's understood: $select, $filter, $orderby, $top, $skip and $count. Anything else is refused (501), and
Power BI then does that step itself.
"""

from __future__ import annotations

import datetime as dt
import decimal
import json
import re
from typing import Any
from xml.sax.saxutils import quoteattr

from sqlglot import exp

ROW = "_row"  # each entity needs a key: its place in the answer
NAMESPACE = "eyetable"


class ODataError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def safe(name: str, taken: set[str]) -> str:
    """A name OData allows, not already taken."""
    base = re.sub(r"\W", "_", name)
    if not re.match(r"[^\W\d]|_", base):
        base = f"_{base}"
    out, n = base[:120], 2
    while out.lower() in taken:
        out, n = f"{base[:115]}_{n}", n + 1
    taken.add(out.lower())
    return out


def edm(type_: str, kind: str) -> str:
    t = (type_ or "").lower()
    if kind == "boolean":
        return "Edm.Boolean"
    if kind == "number":
        if "int" in t:
            return "Edm.Int64"
        return "Edm.Double" if any(w in t for w in ("double", "float", "real")) else "Edm.Decimal"
    if kind == "date":
        return "Edm.DateTimeOffset" if "timestamp" in t or "datetime" in t else "Edm.Date" if "date" in t else "Edm.String"
    return "Edm.String"


def properties(columns: list[dict[str, str]]) -> list[dict[str, str]]:
    """[{name, column, edm}] for columns of {name, type, kind}."""
    taken = {ROW}
    return [{"name": safe(c["name"], taken), "column": c["name"], "edm": edm(c["type"], c["kind"])} for c in columns]


def metadata(entities: list[tuple[str, list[dict[str, str]]]]) -> str:
    types, sets = [], []
    for name, props in entities:
        rows = "".join(f'<Property Name={quoteattr(p["name"])} Type="{p["edm"]}"' + (' Scale="variable"' if p["edm"] == "Edm.Decimal" else "") + "/>"
                       for p in props)
        types.append(f'<EntityType Name={quoteattr(name)}><Key><PropertyRef Name="{ROW}"/></Key>'
                     f'<Property Name="{ROW}" Type="Edm.Int64" Nullable="false"/>{rows}</EntityType>')
        sets.append(f'<EntitySet Name={quoteattr(name)} EntityType={quoteattr(f"{NAMESPACE}.{name}")}/>')
    return ('<?xml version="1.0" encoding="utf-8"?><edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx">'
            f'<edmx:DataServices><Schema Namespace="{NAMESPACE}" xmlns="http://docs.oasis-open.org/odata/ns/edm">{"".join(types)}'
            f'<EntityContainer Name="data">{"".join(sets)}</EntityContainer></Schema></edmx:DataServices></edmx:Edmx>')


def value(v: Any, type_: str) -> Any:
    """A value as JSON writes that type."""
    if v is None:
        return None
    if type_ == "Edm.String":
        return bytes(v).hex() if isinstance(v, (bytes, bytearray, memoryview)) else v if isinstance(v, str) else \
            json.dumps(v, default=str) if isinstance(v, (dict, list)) else str(v)
    if type_ == "Edm.Boolean":
        return bool(v)
    if type_ == "Edm.Int64":
        return int(v)
    if type_ in ("Edm.Decimal", "Edm.Double"):
        f = float(v)
        if f != f or f in (float("inf"), float("-inf")):
            return None if type_ == "Edm.Decimal" else "NaN" if f != f else "INF" if f > 0 else "-INF"
        return Number(v) if isinstance(v, decimal.Decimal) else v
    if type_ == "Edm.Date":
        return v.isoformat()[:10] if isinstance(v, (dt.date, dt.datetime)) else str(v)[:10]
    if isinstance(v, str):
        v = dt.datetime.fromisoformat(v)
    if not isinstance(v, dt.datetime):
        v = dt.datetime.combine(v, dt.time())
    return (v if v.tzinfo else v.replace(tzinfo=dt.timezone.utc)).isoformat()


class Number(float):
    """A decimal written with all its digits."""

    def __new__(cls, v: decimal.Decimal):
        out = super().__new__(cls, v)
        out.text = format(v, "f")
        return out

    def __repr__(self) -> str:
        return self.text


def write_row(names: list[str], types: list[str], row: list[Any], number: int) -> str:
    parts = [f'"{ROW}":{number}']
    for name, t, v in zip(names, types, row):
        x = value(v, t)
        parts.append(f"{json.dumps(name)}:{x!r}" if isinstance(x, Number) else f"{json.dumps(name)}:{json.dumps(x)}")
    return "{" + ",".join(parts) + "}"


# -- the question ----------------------------------------------------------------------

_TOKEN = re.compile(r"""\s*(?:
    (?P<string>'(?:[^']|'')*')
  | (?P<date>\d{4}-\d\d-\d\d(?:T\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:\d\d)?)?)
  | (?P<number>[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<word>[^\W\d]\w*)
  | (?P<mark>[(),]))""", re.X)
_COMPARE = {"eq": exp.EQ, "ne": exp.NEQ, "gt": exp.GT, "ge": exp.GTE, "lt": exp.LT, "le": exp.LTE}


class Filter:
    """$filter, as a condition on columns."""

    def __init__(self, text: str, columns: dict[str, str]):
        self.columns = columns  # property -> column
        self.tokens: list[tuple[str, str]] = []
        at, text = 0, text.strip()
        if len(text) > 20_000:
            raise ODataError("that filter is too long", 501)
        while at < len(text):
            m = _TOKEN.match(text, at)
            if not m:
                raise ODataError(f"this part of the filter isn't understood: {text[at:at + 40]}", 501)
            self.tokens.append((m.lastgroup or "", m.group(m.lastgroup or 0)))
            at = m.end()
            if text[at:].isspace():
                break
        self.at = self.depth = 0

    def read(self) -> exp.Expression:
        tree = self._or()
        if self.at != len(self.tokens):
            raise ODataError(f"this part of the filter isn't understood: {self.tokens[self.at][1]}", 501)
        return tree

    def _next(self) -> tuple[str, str]:
        if self.at >= len(self.tokens):
            raise ODataError("the filter stops too soon")
        self.at += 1
        return self.tokens[self.at - 1]

    def _is(self, text: str) -> bool:
        if self.at < len(self.tokens) and self.tokens[self.at][0] in ("word", "mark") and self.tokens[self.at][1] == text:
            self.at += 1
            return True
        return False

    def _need(self, text: str) -> None:
        if not self._is(text):
            raise ODataError(f"the filter needs a {text} here")

    def _or(self) -> exp.Expression:
        self.depth += 1
        if self.depth > 50:
            raise ODataError("that filter is too deep", 501)
        tree = self._and()
        while self._is("or"):
            tree = exp.or_(tree, self._and())
        self.depth -= 1
        return exp.paren(tree)

    def _and(self) -> exp.Expression:
        tree = self._not()
        while self._is("and"):
            tree = exp.and_(tree, self._not())
        return tree

    def _not(self) -> exp.Expression:
        if self._is("not"):
            return exp.not_(exp.paren(self._not()))
        if self._is("("):
            tree = self._or()
            self._need(")")
            return tree
        left = self._value()
        if isinstance(left, (exp.Escape, exp.Boolean)) and (self.at >= len(self.tokens) or self.tokens[self.at][1] not in _COMPARE):
            return left if isinstance(left, exp.Escape) else exp.EQ(this=exp.Literal.number(1), expression=exp.Literal.number(int(left.this)))
        kind, word = self._next()
        if word == "in":
            self._need("(")
            values = [self._value()]
            while self._is(","):
                values.append(self._value())
            self._need(")")
            return exp.In(this=left, expressions=values)
        if kind != "word" or word not in _COMPARE:
            raise ODataError(f"{word} isn't understood in a filter", 501)
        right = self._value()
        if isinstance(left, exp.Escape):  # contains(x,'y') eq true
            if not isinstance(right, exp.Boolean) or word not in ("eq", "ne"):
                raise ODataError("that comparison isn't understood", 501)
            return left if bool(right.this) == (word == "eq") else exp.not_(exp.paren(left))
        if isinstance(right, exp.Null) or isinstance(left, exp.Null):
            it = left if isinstance(right, exp.Null) else right
            if word not in ("eq", "ne"):
                raise ODataError("null is only equal or not equal", 501)
            blank = exp.Is(this=it, expression=exp.Null())
            return blank if word == "eq" else exp.not_(blank)
        tree = _COMPARE[word](this=left, expression=right)
        if word == "ne":  # to OData, blank isn't equal to a value
            for side in (left, right):
                if not isinstance(side, (exp.Literal, exp.Boolean)):
                    tree = exp.or_(tree, exp.Is(this=side.copy(), expression=exp.Null()))
            return exp.paren(tree)
        return tree

    def _value(self) -> exp.Expression:
        kind, text = self._next()
        if kind == "string":
            return exp.Literal.string(text[1:-1].replace("''", "'"))
        if kind == "date":
            return exp.Literal.string(text)
        if kind == "number":
            return exp.Literal.number(text)
        if text in ("true", "false"):
            return exp.Boolean(this=text == "true")
        if text == "null":
            return exp.Null()
        if kind == "word" and self._is("("):
            if text not in ("contains", "startswith", "endswith", "tolower", "toupper"):
                raise ODataError(f"{text}() isn't understood in a filter", 501)
            first = self._value()
            if text in ("tolower", "toupper"):
                self._need(")")
                return (exp.Lower if text == "tolower" else exp.Upper)(this=first)
            self._need(",")
            part = self._value()
            self._need(")")
            if not isinstance(part, exp.Literal):
                raise ODataError(f"{text}() needs a text in quotes", 501)
            like = re.sub(r"([!%_\[])", r"!\1", part.name)
            like = f"{'' if text == 'startswith' else '%'}{like}{'' if text == 'endswith' else '%'}"
            return exp.Escape(this=exp.Like(this=first, expression=exp.Literal.string(like)), expression=exp.Literal.string("!"))
        if kind == "word" and text in self.columns:
            return exp.column(self.columns[text], quoted=True)
        raise ODataError(f"there's no column {text}")


def question(options: dict[str, str], props: list[dict[str, str]]) -> dict[str, Any]:
    """{columns, where, order, top, skip, count} from the address's $ options."""
    columns = {p["name"]: p["column"] for p in props}
    for name in options:
        if name.startswith("$") and name not in ("$select", "$filter", "$orderby", "$top", "$skip", "$count", "$format"):
            raise ODataError(f"{name} isn't supported", 501)

    def number(name: str) -> int | None:
        if name not in options:
            return None
        if not re.fullmatch(r"\d{1,15}", options[name]):
            raise ODataError(f"{name} is a number")
        return int(options[name])

    picked = [n.strip() for n in options.get("$select", "").split(",") if n.strip()]
    wrong = [n for n in picked if n not in columns and n not in ("*", ROW)]
    if wrong:
        raise ODataError(f"there's no column {', '.join(wrong)}")
    chosen = [p for p in props if not picked or "*" in picked or p["name"] in picked]
    order = []
    for part in filter(None, (x.strip() for x in options.get("$orderby", "").split(","))):
        words = part.split()
        if len(words) > 2 or words[0] not in columns and words[0] != ROW or (words[1:] or ["asc"])[0] not in ("asc", "desc"):
            raise ODataError(f"this order isn't understood: {part}", 501)
        if words[0] != ROW:
            order.append((columns[words[0]], words[1:] == ["desc"]))
    return {"props": chosen, "where": Filter(options["$filter"], columns).read() if options.get("$filter", "").strip() else None,
            "order": order, "top": number("$top"), "skip": number("$skip") or 0, "count": options.get("$count") == "true"}
