"""What changed since a table's last load, said in a sentence or two, with what to do about it.

Two kinds of change, both of which are warnings: the load carries on.

  schema   columns that came, went, were renamed or hold another type now. Told once, and kept on the
           table until someone says they've seen it.
  data     a load that doesn't look like the ones before: far fewer or more rows, or columns that hold
           something else (a CSV whose columns were shifted in Excel, say). Told at every load until it
           looks normal again, or someone says this is how it is now.

And one that can't carry on: `Held`, when rows have nowhere right to go (a table's natural key is gone
from the source). The table is left exactly as it was, and says so.

What a table normally looks like is kept as a small profile per column (`Watch.shape`), from a sample of
each load: how full it is, what its values look like, their usual size, and fingerprints of some values.
It's a rough check on purpose: it looks for loads gone wrong, not for bad rows.
"""

from __future__ import annotations

import datetime as dt
import re
import statistics
import zlib
from collections import Counter
from collections.abc import Iterable, Iterator
from decimal import Decimal
from typing import Any

SAMPLE_ROWS = 2000  # looked at from the start of a load
PER_BATCH = 50  # and then from each batch
MARKS = 64  # value fingerprints kept per column
ENOUGH = 20  # values to have seen, before and now, to say anything about a column
MOST_SAID = 4  # columns named in one warning

_NUMBER = re.compile(r"[-+(]?\s*[$€£]?\s*-?(\d[\d,]*\.?\d*|\.\d+)([eE][-+]?\d+)?\s*%?\)?")
_DATE = re.compile(r"\d{4}-\d\d?-\d\d?([T ].*)?|\d{1,2}[/.]\d{1,2}[/.]\d{2,4}( .*)?")
_GUID = re.compile(r"\{?[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\}?")
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_SAID = {"number": "numbers", "date": "dates", "email": "email addresses", "id": "long IDs", "code": "codes with digits in them",
         "words": "words", "yes/no": "yes/no values", "nested": "nested data"}
_FAMILIES = {"bigint": "number", "double": "number", "numeric": "number", "date": "date", "timestamp": "date", "timestamptz": "date",
             "boolean": "yes/no", "text": "text", "varchar": "text", "json": "nested data", "time": "time", "binary": "binary"}


class Held(ValueError):
    """A load that would have had to throw something away: the table was left as it was. `todo` is what to do."""

    def __init__(self, text: str, todo: str):
        super().__init__(text)
        self.text, self.todo = text, todo


def warning(kind: str, text: str, todo: str) -> dict[str, str]:
    return {"kind": kind, "text": text, "todo": todo}


def said(w: dict[str, str]) -> str:
    return f"{w['text']} {w['todo']}".strip()


# -- what a load looks like ------------------------------------------------------------


def look_of(value: Any) -> str | None:
    """What a value looks like, whatever type it came as; None for an empty one."""
    if value is None:
        return None
    if isinstance(value, bool):
        return "yes/no"
    if isinstance(value, (int, float, Decimal)):
        return "number"
    if isinstance(value, (dt.date, dt.time)):
        return "date"
    if isinstance(value, (dict, list)):
        return "nested"
    if not isinstance(value, str):
        return "code"
    s = value.strip()
    if not s:
        return None
    s = s[:200]
    for look, pattern in (("number", _NUMBER), ("date", _DATE), ("id", _GUID), ("email", _EMAIL)):
        if pattern.fullmatch(s):
            return look
    return "code" if any(c.isdigit() for c in s) else "words"


def _mark(value: Any) -> int:
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        try:
            value = repr(float(value))  # 5, 5.0 and Decimal("5.00") are the same value
        except OverflowError:
            pass
    return zlib.crc32(str(value).strip().encode("utf-8", "replace"))


class Watch:
    """Looks at a load's rows on their way in."""

    def __init__(self) -> None:
        self.rows = self.seen = 0
        self.columns: dict[str, dict[str, Any]] = {}
        self._names: dict[str, str] = {}

    def over(self, batches: Iterable[list[dict[str, Any]]]) -> Iterator[list[dict[str, Any]]]:
        for batch in batches:
            take = max(PER_BATCH, SAMPLE_ROWS - self.seen)
            self.rows += len(batch)
            # every row's column names, so one that only shows up late isn't missed
            for name in batch[0] if batch else ():
                self._column(name)
            for name in sorted(set().union(*batch) - self._names.keys()):
                self._column(name)
            for record in batch[:take]:
                self.seen += 1
                for key, value in record.items():
                    look = look_of(value)
                    if look is None:
                        continue
                    c = self.columns[self._names[key]]
                    c["looks"][look] += 1
                    c["marks"].add(_mark(value))
                    if len(c["marks"]) > 4 * SAMPLE_ROWS:
                        c["marks"] = set(sorted(c["marks"])[:SAMPLE_ROWS])
                    if len(c["sizes"]) < 4 * SAMPLE_ROWS:
                        c["sizes"].append(abs(float(value)) if look == "number" and not isinstance(value, str) else len(str(value)))
            yield batch

    def _column(self, key: str) -> None:
        from eyetable.identifiers import column_name
        from eyetable.store import RESERVED_COLUMNS, STATEMENT_COLUMN

        if key in self._names:
            return
        name = key if key == STATEMENT_COLUMN else column_name(key)
        if name.lower() in RESERVED_COLUMNS:
            name += "_src"
        base, n = name, 2
        while name in self.columns:  # as the table's own columns are named
            name, n = f"{base}_{n}", n + 1
        self._names[key] = name
        self.columns[name] = {"looks": Counter(), "marks": set(), "sizes": []}

    def shape(self, kinds: dict[str, str]) -> dict[str, Any]:
        columns = {}
        for name, c in self.columns.items():
            filled = sum(c["looks"].values())
            columns[name] = {
                "kind": kinds.get(name), "seen": self.seen, "filled": filled, "looks": dict(c["looks"]),
                "size": statistics.median(c["sizes"]) if c["sizes"] else None, "distinct": len(c["marks"]),
                "marks": sorted(c["marks"])[:MARKS]}  # the smallest: the same ones, whatever order rows come in
        return {"rows": self.rows, "columns": columns}


# -- comparing two ---------------------------------------------------------------------


def _top(c: dict[str, Any]) -> tuple[str | None, float]:
    if not c["filled"]:
        return None, 0.0
    look = max(c["looks"], key=c["looks"].get)
    return look, c["looks"][look] / c["filled"]


def _full(c: dict[str, Any]) -> float:
    return c["filled"] / c["seen"] if c["seen"] else 0.0


def _alike(a: dict[str, Any], b: dict[str, Any]) -> float:
    """How much two columns' values are the same ones, from 0 to 1."""
    x, y = set(a["marks"]), set(b["marks"])
    both = sorted(x | y)[:MARKS]
    return sum(1 for m in both if m in x and m in y) / len(both) if both else 0.0


def _list(names: list[str]) -> str:
    more = len(names) - MOST_SAID
    names = names[:MOST_SAID] + ([f"{more} more"] if more > 0 else [])
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _renamed(gone: list[str], new: list[str], was: dict[str, Any], now: dict[str, Any]) -> dict[str, str]:
    """{old name: new name} for columns that left while one holding the same values arrived."""
    pairs: dict[str, str] = {}
    scores = sorted(((_alike(was[g], now[n]), g, n) for g in gone for n in new
                     if was[g]["distinct"] >= 2 and _top(was[g])[0] == _top(now[n])[0]), reverse=True)
    for score, g, n in scores:
        if score >= 0.5 and g not in pairs and n not in pairs.values():
            pairs[g] = n
    return pairs


def compare_columns(table: str, was: dict[str, Any], now: dict[str, Any], *, full: bool, kept: bool = False,
                    views: list[str] | None = None, key: list[str] | None = None, increment: str | None = None
                    ) -> list[dict[str, str]]:
    """The schema changes since the last load. `full`: every column the source has should be here (an
    incremental load may bring few rows). `kept`: the table still has the columns that left."""
    out: list[dict[str, str]] = []
    a, b = was["columns"], now["columns"]
    if not a or not b:  # no rows then, or none now
        return out
    # a column that's hardly ever filled comes and goes with the rows that have it (an API's, mostly)
    gone = [c for c in a if c not in b and _full(a[c]) >= (0.05 if full else 0.5) and (full or now["rows"] >= ENOUGH)]
    new = [c for c in b if c not in a]
    if len(gone) >= 3 and len(gone) >= len(a) * 0.6 and len(new) >= len(b) * 0.6:
        return [warning("schema", f"Almost every column name in {table} changed: {_list(gone)} are gone, and {_list(new)} are new.",
                        "The heading row may be missing or in another place, or this may be a different file. "
                        "Check the source, then load it again.")]
    pairs = _renamed(gone, new, a, b)
    for old, name in pairs.items():
        text = f"{old} looks like it was renamed to {name} at the source."
        if kept:
            text += f" {table} keeps {old}, empty in the rows of this load."
        out.append(warning("schema", text, _where_used(table, old, name, views, key, increment)))
    gone = [c for c in gone if c not in pairs]
    if gone:
        many = len(gone) > 1
        text = f"{_list(gone)} {'are' if many else 'is'} no longer in the source, so {'they were' if many else 'it was'} "
        text += f"kept in {table} and loaded as NULL" if kept else f"dropped from {table}"
        text += f" (views depend on {table}: {', '.join(views)})." if views else "."
        used = [c for c in gone if c in (key or []) or c == increment]
        out.append(warning("schema", text, _where_used(table, used[0] if used else gone[0], None, views, key, increment)))
    new = [c for c in new if c not in pairs.values()]
    if new:
        out.append(warning("schema", f"{_list(new)} {'are' if len(new) > 1 else 'is'} new in the source, and "
                           f"{'were' if len(new) > 1 else 'was'} added to {table}.", "Nothing to do, unless you want to use it."
                           if len(new) == 1 else "Nothing to do, unless you want to use them."))
    for c in a:
        if c not in b or not a[c]["filled"] or not b[c]["filled"]:
            continue
        x, y = _FAMILIES.get(a[c]["kind"] or "", a[c]["kind"]), _FAMILIES.get(b[c]["kind"] or "", b[c]["kind"])
        if x and y and x != y and _top(a[c])[0] == _top(b[c])[0]:  # another look altogether is compare_values' to say
            other = b[c]["filled"] - b[c]["looks"].get(_top(a[c])[0], 0)
            why = f" ({other:,} of the {b[c]['filled']:,} values checked aren't {_SAID.get(_top(a[c])[0], 'like the rest')})" if other else ""
            out.append(warning("schema", f"{c} was a {x} column and now comes as {y}{why}.",
                               f"Anything that sums, sorts or compares {c} may need changing, or have the odd values fixed at the source."))
    return out


def _where_used(table: str, old: str, new: str | None, views: list[str] | None, key: list[str] | None, increment: str | None) -> str:
    if old == increment:
        return (f"Incremental loads went by it, so they load in full until you choose {new or 'another column'} "
                "as the incremental column in Preview Data.")
    if old in (key or []):
        return f"It's part of {table}'s natural key: choose the key again in Preview Data."
    if new:
        return f"Point anything that uses {old} at {new}" + (f", starting with {', '.join(views)}." if views else ".")
    if views:
        return f"Check that {', '.join(views)} still {'gives' if len(views) == 1 else 'give'} what you expect."
    return "If a report or model uses it, change that; if it should still be there, check the source."


def far_fewer(rows: int, usual: int | None) -> bool:
    """Too few rows for a full load to be believed about which ones were deleted."""
    return bool(usual) and usual - rows >= ENOUGH and rows < usual * 0.5


def compare_values(table: str, was: dict[str, Any], now: dict[str, Any], *, full: bool, not_deleted: bool = False) -> list[dict[str, str]]:
    """At most one warning: how this load doesn't look like the ones before it."""
    parts: list[str] = []
    a, b = was["columns"], now["columns"]
    if full and was["rows"] is not None:
        before, rows = was["rows"], now["rows"]
        if before and not rows:
            parts.append(f"It brought no rows; the one before had {before:,}.")
        elif abs(rows - before) >= ENOUGH and (far_fewer(rows, before) or rows > before * 3):
            parts.append(f"It brought {rows:,} rows, where {before:,} is usual.")
        if not_deleted and parts:
            parts.append("The rows that didn't come were not marked as deleted.")
    both = [c for c in a if c in b and a[c]["seen"] >= ENOUGH and b[c]["seen"] >= ENOUGH]
    swapped, odd = {}, {}
    for c in both:
        x, y = a[c], b[c]
        if _full(x) >= 0.9 and _full(y) <= 0.2:
            odd[c] = f"{c} is {'' if not y['filled'] else 'almost '}empty"
            continue
        if x["filled"] < ENOUGH or y["filled"] < ENOUGH:
            continue
        same = _alike(x, y)
        (look, share), (look_now, _) = _top(x), _top(y)
        if same <= 0.1 and y["distinct"] >= 3:  # does it hold what another column did?
            others = sorted(((_alike(a[o], y), o) for o in both if o != c), reverse=True)
            if others and others[0][0] >= 0.5:
                swapped[c] = others[0][1]
                continue
        if share >= 0.9 and y["looks"].get(look, 0) / y["filled"] < 0.5:
            odd[c] = f"{c} was {_SAID[look]} and is now mostly {_SAID[look_now]}"
        elif look == look_now == "number" and x["size"] and y["size"] and not 0.01 < y["size"] / x["size"] < 100 and same <= 0.1:
            odd[c] = f"{c} is usually around {_round(x['size'])} and is now around {_round(y['size'])}"
        elif look == "words" and 2 <= x["distinct"] <= 20 and x["filled"] >= 50 and same == 0:
            odd[c] = f"{c} has none of its usual values"
    if swapped:
        parts.append(_list([f"{c} now holds what was in {o}" for c, o in swapped.items()]) + ".")
    if odd:
        parts.append(_list(list(odd.values())) + ".")
    if not parts:
        return []
    if not_deleted and full:
        todo = "Check the source, and load it again if rows are missing by mistake"
    elif swapped or len([c for c in odd if "empty" not in odd[c]]) >= 2:
        parts.append("The columns may have been moved around in the file.")
        todo = "Put the columns back in order and load it again"
    else:
        todo = "Check the source, and load it again if it's wrong"
    then = " (the next full load then marks the missing rows as deleted)" if not_deleted and full else ""
    return [warning("data", f"This load of {table} doesn't look like the ones before. " + " ".join(parts),
                    todo + f"; if this is how it should be from now on, press That's expected{then}.")]


def _round(n: float) -> str:
    return f"{n:,.0f}" if n >= 10 else f"{n:.2g}"


def next_normal(was: dict[str, Any] | None, now: dict[str, Any], full: bool, odd: bool) -> dict[str, Any]:
    """What the table's next load is compared with. A load that looked odd doesn't become normal by itself;
    an incremental load's few rows only add to what's known."""
    if was is None or not was["columns"]:
        return {**now, "rows": now["rows"] if full else None}
    columns = dict(now["columns"])
    for c, old in was["columns"].items():
        if c in columns:
            if odd:
                columns[c] = old
            elif not full:
                # a column with nothing in it comes as text, which says nothing about what it holds
                kind = columns[c]["kind"] if columns[c]["filled"] or not old["filled"] else None
                columns[c] = {**old, "kind": kind or old["kind"]}
        elif not full or not now["columns"] or _full(old) < 0.05:
            columns[c] = old
    if not full:  # a column that left has been said once, unless this load was too small to tell
        for c in [c for c in columns if c not in now["columns"] and _full(columns[c]) >= 0.5 and now["rows"] >= ENOUGH]:
            del columns[c]
    return {"rows": was["rows"] if odd or not full else now["rows"], "columns": columns}
