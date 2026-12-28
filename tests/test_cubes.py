"""Fast models (cubes.py) and which rows of a model each person sees."""

import decimal
import os
import random
import uuid

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eyetable import cubes, modeling
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.signin import Person, SignIn
from eyetable.store import CoreStore

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PG = os.environ.get("EYETABLE_TEST_DATABASE_URL")
SQL = "select * from invoices i left outer join lines l on l.inv = i.inv left outer join buyers b on b.buyer = i.buyer"


def csvs(seed=1, invoices=60):
    r = random.Random(seed)
    inv, lines = ["inv,buyer,unit,claim,total,issued"], ["inv,line,item,qty,amount"]
    for i in range(1, invoices + 1):
        n = r.choice([0, 1, 2, 5])  # some invoices have no lines
        amounts = [r.randint(1, 900) for _ in range(n)]
        unit = r.choice(["North", "South", "East", ""])  # and some no unit
        inv.append(f"{i},{r.randint(1, 5)},{unit},{r.choice(['DME', 'NCPDP', 'VAX'])},{sum(amounts)}.50,2026-0{r.randint(1, 9)}-01")
        lines += [f"{i},{j},{r.choice('ABC')},{r.randint(1, 4)},{a}" for j, a in enumerate(amounts)]
    return {"invoices": inv, "lines": lines, "buyers": ["buyer,region", "1,West", "2,West", "3,Mid", "4,Mid"]}  # buyer 5 isn't listed


class Here:
    """An eyetable with a model over three loaded tables."""

    def __init__(self, store):
        self.store, self.signin = store, SignIn(TOKEN, allowed=None)
        self.engine = Engine(store, environ={"EYETABLE_SECRET_KEY": Fernet.generate_key().decode()})
        self.app = create_app(self.engine, TOKEN, signin=self.signin, requests_per_minute=100_000)
        self.client, self.fast = TestClient(self.app), self.app.state.fast_models
        self.load(csvs())
        self.post("/api/models", name="sales", sql=SQL)

    def load(self, tables):
        for name, rows in tables.items():
            self.engine.ingest_upload(name, f"{name}.csv", ("\n".join(rows) + "\n").encode(), create=not self.store.source_exists(name))

    def post(self, path, status=200, headers=AUTH, method="POST", **body):
        r = self.client.request(method, path, json=body, headers=headers)
        assert r.status_code == status, r.text
        return r.json()

    def ask(self, dims=(), measures=(), headers=AUTH, status=200, **more):
        return self.post("/api/models/sales/query", status, headers, dimensions=list(dims),
                         measures=[{"field": f, "agg": a} for a, f in measures], **more)

    def person(self, email, role="reader", **access):
        self.signin.directory.save_user(email, role, access=access)
        return {"Authorization": f"Bearer {self.signin.session_for(Person(email, 'google', None))['session']}"}


@pytest.fixture(params=["sqlite", "postgres"])
def here(request, tmp_path):
    if request.param == "sqlite":
        s = CoreStore(f"sqlite:///{(tmp_path / 'core.db').as_posix()}")
        s.init()
        yield Here(s)
        return
    if not PG:
        pytest.skip("set EYETABLE_TEST_DATABASE_URL to a Postgres database")
    n = uuid.uuid4().hex[:8]
    s = CoreStore(PG, data_schema=f"d_{n}", meta_schema=f"m_{n}")
    try:
        s.init()
        yield Here(s)
    finally:
        with s.db.begin() as conn:
            conn.execute(sa.text(f"DROP SCHEMA IF EXISTS d_{n} CASCADE"))
            conn.execute(sa.text(f"DROP SCHEMA IF EXISTS m_{n} CASCADE"))
        s.db.dispose()


def plain(rows):
    def value(v):
        if isinstance(v, bool) or v is None:
            return str(v)
        if isinstance(v, (int, float, decimal.Decimal)):
            return f"{float(v):.6f}"
        return str(v).replace("T", " ")
    return sorted([value(v) for v in r] for r in rows)


def test_the_kept_totals_give_the_same_answers_as_the_real_rows(here):
    assert here.fast.refresh_due() == 1
    row = here.store.get_model("sales")
    assert here.store.get_model_fast("sales").state == "ready", here.store.get_model_fast("sales").problem
    model = here.fast.compile(row)
    r = random.Random(7)
    dims = ["invoices_unit", "invoices_claim", "invoices_buyer", "invoices_issued", "lines_item", "lines_qty", "buyers_region"]
    numbers = ["invoices_total", "lines_amount", "lines_qty", "invoices_buyer"]
    from_kept = 0
    for n in range(250):
        some = r.sample(dims, r.randint(0, 3))
        measures = [{"field": r.choice(numbers), "agg": r.choice(modeling.AGGREGATES)} for _ in range(r.randint(0 if some else 1, 3))]
        filters = r.choice([[], [], [{"field": "invoices_claim", "op": "=", "value": "DME"}], [{"field": "lines_item", "op": "in", "value": ["A", "B"]}],
                            [{"field": "invoices_unit", "op": "is null"}], [{"field": "invoices_unit", "op": "!=", "value": "North"}],
                            [{"field": "invoices_issued", "op": ">=", "value": "2026-05-01"}], [{"field": "buyers_region", "op": "like", "value": "W%"}]])
        limits = r.choice([None, None, [], [{"invoices_unit": ["North", "South"], "invoices_claim": ["DME"]}],
                           [{"invoices_unit": ["North"], "invoices_claim": None}, {"invoices_unit": [None], "invoices_claim": ["VAX", "DME"]}],
                           [{"invoices_unit": None, "invoices_claim": None}]])
        found = here.fast.ask(row, lambda cube, dialect: cubes.answer(
            cube, dialect, some, measures, filters, None, limits, lambda t: here.store.qualified(here.store.ref(here.store.meta_schema, t))), 10_000)
        real = here.fast.run(modeling.query_sql(model, model["dialect"], some, measures, filters, None, limits), "eyetable", 10_000, 30)
        if found:
            from_kept += 1
            assert found[0].columns == real.columns
            assert plain(found[0].rows) == plain(real.rows), (some, measures, filters, limits)
    assert from_kept > 60  # and it isn't by never answering


def test_an_invoices_total_is_never_counted_once_per_line(here):
    here.load({"invoices": ["inv,buyer,unit,claim,total,issued", "1,1,North,DME,1000,2026-01-01"],
               "lines": ["inv,line,item,qty,amount", *[f"1,{i},{'AB'[i % 2]},1,200" for i in range(5)]]})
    wanted = [("sum", "invoices_total"), ("count", "invoices_total"), ("avg", "invoices_total"), ("sum", "lines_amount"), ("count", "lines_amount")]
    before = here.ask(measures=wanted)
    here.fast.refresh_due()
    after = here.ask(measures=wanted)
    assert before["as_of"] is None and after["as_of"]
    assert [float(v) for v in before["rows"][0]] == [float(v) for v in after["rows"][0]] == [1000, 1, 1000, 1000, 5]
    by_item = here.ask(["lines_item"], [("sum", "invoices_total")])  # an invoice is under both its items, once in each
    assert [[a, float(b)] for a, b in by_item["rows"]] == [["A", 1000], ["B", 1000]] and by_item["as_of"] is None
    again = here.ask(["lines_item"], [("sum", "invoices_total")])
    assert again["rows"] == by_item["rows"] and again["as_of"]  # kept, now that it was asked


def test_a_load_refreshes_them(here, monkeypatch):
    fast = here.fast
    assert here.client.get("/api/models/sales", headers=AUTH).json()["fast"]["state"] == "waiting"
    assert fast.refresh_due() == 1 and fast.refresh_due() == 0
    count = lambda: here.ask(measures=[("count", "invoices_total")])["rows"][0][0]  # noqa: E731
    here.ask(["lines_item"], [("sum", "invoices_total")])  # one for the real rows
    here.load({"invoices": csvs(2, 20)["invoices"]})
    assert count() == 60  # as of the last refresh, until the next
    monkeypatch.setattr(fast, "loading", lambda: True)
    assert fast.refresh_due() == 0  # not while loads are going on
    monkeypatch.setattr(fast, "loading", lambda: False)
    assert fast.refresh_due() == 1
    assert count() == 20
    warm = here.ask(["lines_item"], [("sum", "invoices_total")])
    assert warm["as_of"]  # asked again by the refresh
    here.engine.ingest_upload("other", "o.csv", b"a\n1\n", create=True)
    assert fast.refresh_due() == 0  # nothing of the model's
    names = [t for t in sa.inspect(here.store.db).get_table_names(schema=here.store.meta_schema) if t.startswith("et_cube_")]
    assert len(names) == len(here.store.get_model_fast("sales").cube["parts"])  # the ones before are gone
    here.post("/api/models/sales", method="DELETE")
    assert not [t for t in sa.inspect(here.store.db).get_table_names(schema=here.store.meta_schema) if t.startswith("et_cube_")]


def test_changing_the_model_or_turning_it_off(here):
    here.fast.refresh_due()
    here.post("/api/models", name="sales", replace=True, sql="select i.total, i.unit from invoices i where i.claim = 'DME'")
    total = here.ask(measures=[("sum", "invoices_total")])
    assert total["as_of"] is None  # never the old model's
    here.fast.refresh_due()
    assert here.ask(measures=[("sum", "invoices_total")])["rows"] == total["rows"]
    assert here.post("/api/models/sales/fast", enabled=False)["enabled"] is False
    assert here.fast.refresh_due() == 0 and here.ask(measures=[("sum", "invoices_total")])["as_of"] is None
    assert here.post("/api/models/sales/fast", enabled=True, keep=["INVOICES_total"])["keep"] == ["invoices_total"]
    assert here.fast.refresh_due() == 1
    assert here.ask(["invoices_total"])["as_of"]  # an amount: kept by because it was asked for
    here.post("/api/models/sales/fast", 400, keep=["nope"])


def test_too_many_combinations_keeps_fewer(here, monkeypatch):
    monkeypatch.setattr(cubes, "MOST_ROWS", 12)
    here.fast.refresh_due()
    kept = here.store.get_model_fast("sales")
    assert kept.state == "ready" and all(p["rows"] <= 12 for p in kept.cube["parts"])
    assert here.ask(measures=[("sum", "invoices_total")])["as_of"]


def test_the_query_window_cannot_read_them(here):
    here.fast.refresh_due()
    name = here.store.get_model_fast("sales").cube["parts"][0]["name"]
    assert "et_cube" not in here.client.get("/api/schema", headers=AUTH).text
    assert here.store.is_work_table(name)
    if here.store.db.dialect.name == "sqlite":
        here.post("/api/query", 400, sql=f"select * from {name}")


def test_one_that_fails_says_so_and_still_answers(here, monkeypatch):
    monkeypatch.setattr(here.fast, "run", lambda *a: 1 / 0)
    here.fast.refresh_due()
    shown = here.client.get("/api/models/sales", headers=AUTH).json()["fast"]
    assert shown["state"] == "failed" and "division" in shown["problem"]
    assert here.ask(measures=[("count", "invoices_total")])["rows"][0][0] == 60
    assert here.fast.refresh_due() == 0  # tried again after the next load, not over and over


# -- which rows each person sees --------------------------------------------------------


@pytest.mark.parametrize("fast", [True, False])
def test_people_see_the_rows_they_are_given_and_no_others(here, fast):
    ann, bob = here.person("ann@x.co"), here.person("bob@x.co")  # no tags: they see no table at all
    assert here.client.get("/api/models", headers=ann).json() == []
    here.ask(["invoices_unit"], headers=ann, status=404)
    got = here.post("/api/models/sales/limits", method="PUT", fields=["invoices_unit", "invoices_claim"])
    assert ["North", "DME"] in got["values"] and [p["email"] for p in got["people"]] == ["ann@x.co", "bob@x.co"]
    if fast:
        here.fast.refresh_due()
    here.post("/api/models/sales/limits/ann@x.co", method="PUT", rules=[{"invoices_unit": ["North", "South"], "invoices_claim": ["DME"]}])
    [listed] = here.client.get("/api/models", headers=ann).json()
    assert listed["name"] == "sales" and listed["sql"] is None
    mine = here.ask(["invoices_unit", "invoices_claim"], [("sum", "invoices_total"), ("sum", "lines_amount")], headers=ann)
    everything = here.ask(["invoices_unit", "invoices_claim"], [("sum", "invoices_total"), ("sum", "lines_amount")])
    assert plain(mine["rows"]) == plain([r for r in everything["rows"] if r[0] in ("North", "South") and r[1] == "DME"])
    assert mine["sql"] is None and bool(mine["as_of"]) == fast
    # a question that doesn't mention the columns, one that asks for the others, and one only the real rows can answer
    total = here.ask(measures=[("sum", "invoices_total")], headers=ann)["rows"][0][0]
    assert float(total) == pytest.approx(sum(float(r[2]) for r in mine["rows"]))
    other = here.ask(["invoices_unit"], headers=ann, filters=[{"field": "invoices_claim", "op": "=", "value": "VAX"}])
    assert other["rows"] == []
    items = here.ask(["lines_item"], [("count_distinct", "invoices_inv")], headers=ann)
    assert sum(r[1] for r in items["rows"]) < sum(r[1] for r in here.ask(["lines_item"], [("count_distinct", "invoices_inv")])["rows"])
    here.ask(["invoices_unit"], headers=bob, status=404)  # nobody gave Bob anything
    shown = here.client.get("/api/models/sales", headers=ann).json()
    assert shown["sql"] is None and shown["sees"] == "invoices_unit North, South and invoices_claim DME"
    assert "left outer join" not in str(shown).lower() and "LEFT JOIN" not in str(shown)
    assert here.client.get("/api/lineage?model=sales", headers=ann).status_code == 404


def test_someone_who_sees_every_table_still_gets_only_their_rows_of_the_model(here):
    dev, power = here.person("dev@x.co", "operator", all=True), here.person("pow@x.co", "power")
    here.post("/api/models/sales/limits", method="PUT", fields=["invoices_unit"])
    assert here.ask(["invoices_unit"], headers=dev)["rows"] == []
    here.post("/api/models/sales/limits/dev@x.co", method="PUT", rules=[{"invoices_unit": ["East", None]}])
    assert here.ask(["invoices_unit"], headers=dev)["rows"] == [[None], ["East"]] or \
        sorted(map(str, here.ask(["invoices_unit"], headers=dev)["rows"])) == ["['East']", "[None]"]
    assert len(here.ask(["invoices_unit"], headers=power)["rows"]) == 4
    limits = here.client.get("/api/models/sales/limits", headers=power).json()
    assert [p["sees_tables"] for p in limits["people"]] == [True]  # the page warns: the tables themselves aren't limited
    assert here.client.get("/api/models/sales/limits", headers=dev).status_code == 403
    here.post("/api/models/sales/limits/dev@x.co", 403, dev, "PUT", rules=[{"invoices_unit": None}])
    # they can't get round it by changing what the columns mean, or by starting it over
    here.post("/api/models", 403, dev, name="sales", replace=True, sql="select i.total, 'East' as invoices_unit from invoices i")
    here.post("/api/models/sales", 403, dev, "DELETE")


def test_rules_fail_shut(here):
    ann = here.person("ann@x.co")
    here.post("/api/models/sales/limits", method="PUT", fields=["invoices_unit"])
    rule = [{"invoices_unit": ["North"]}]
    here.post("/api/models/sales/limits/ann@x.co", method="PUT", rules=rule)
    here.post("/api/models/sales/limits/ann@x.co", 400, method="PUT", rules=[{}])  # would have meant every row
    here.post("/api/models/sales/limits/ann@x.co", 400, method="PUT", rules=[{"invoices_claim": ["DME"]}])
    here.post("/api/models/sales/limits/nobody@x.co", 404, method="PUT", rules=rule)
    here.post("/api/models/sales/limits", 400, method="PUT", fields=["nope"])
    # the column goes from the model: nothing rather than everything
    here.post("/api/models", name="sales", replace=True, sql="select i.total from invoices i")
    here.ask(measures=[("sum", "invoices_total")], headers=ann, status=400)
    here.post("/api/models", name="sales", replace=True, sql=SQL)
    assert len(here.ask(["invoices_unit"], headers=ann)["rows"]) == 1
    # another column: what was given for the old ones is gone
    here.post("/api/models/sales/limits", method="PUT", fields=["invoices_unit", "invoices_claim"])
    assert here.store.model_rules("sales") == {}
    here.ask(["invoices_unit"], headers=ann, status=404)
    # removed and added again: from nothing
    here.post("/api/models/sales/limits/ann@x.co", method="PUT", rules=[{"invoices_unit": None, "invoices_claim": None}])
    here.client.delete("/api/admin/users/ann@x.co", headers=AUTH)
    assert here.store.model_rules("sales") == {}


def test_a_shared_key_does_not_open_a_model_with_row_limits(here):
    api = here.post("/api/models/sales/api", enabled=True, dimensions=["invoices_unit"], measures=[{"field": "invoices_total", "agg": "sum"}])
    url = f"{api['path']}?key={api['key']}"
    assert here.client.get(url).json()["as_of"] is None
    here.fast.refresh_due()
    page = here.client.get(url).json()
    assert page["row_count"] == 4 and page["as_of"]
    here.post("/api/models/sales/limits", method="PUT", fields=["invoices_unit"])
    assert here.client.get(url).status_code == 403
    ann = here.person("ann@x.co")
    here.post("/api/models/sales/limits/ann@x.co", method="PUT", rules=[{"invoices_unit": ["North"]}])
    assert [r["invoices_unit"] for r in here.client.get(api["path"], headers=ann).json()["rows"]] == ["North"]


def test_capitals_do_not_matter_where_they_did_not_in_the_source():
    cube = {"fields": {"u": {"table": "t", "kind": "text", "type": "text"}}, "fold": True,
            "parts": [{"table": "t", "name": "c", "rows": 1, "dims": {"u": "d0"}, "cells": {"u": {"count": "m0"}}, "types": {}}]}
    sql = cubes.answer(cube, "postgresql", ["u"], [], [{"field": "u", "op": "=", "value": "Dme"}], None, [{"u": ["North"]}]).sql("postgres")
    assert "LOWER(\"d0\") = 'dme'" in sql and "LOWER(\"d0\") IN ('north')" in sql
