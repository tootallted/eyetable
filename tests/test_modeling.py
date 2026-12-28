"""Models (modeling.py): joined tables whose aggregates count each table's row once."""

import os
import sqlite3
import uuid

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eyetable import modeling
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.signin import Person, SignIn

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
KEY = Fernet.generate_key().decode()
HEADER = b"InvNumber,NumberOfLines,TotalAmount\n1,3,10000\n2,2,5000\n3,1,1000\n"
LINES = b"InvNumber,LineNumber,LineAmount\n1,1,8000\n1,2,1500\n1,3,500\n2,1,3000\n2,2,2000\n3,1,1000\n"
MODEL = "SELECT * FROM invoiceheader h LEFT OUTER JOIN invoiceline l ON l.invnumber = h.invnumber"

COLS = {"InvoiceHeader": [{"name": "InvNumber", "type": "INTEGER"}, {"name": "NumberOfLines", "type": "INTEGER"},
                          {"name": "TotalAmount", "type": "NUMERIC"}],
        "InvoiceLine": [{"name": "InvNumber", "type": "INTEGER"}, {"name": "LineNumber", "type": "INTEGER"},
                        {"name": "LineAmount", "type": "NUMERIC"}]}
KEYS = {"InvoiceHeader": ["InvNumber"], "InvoiceLine": ["InvNumber", "LineNumber"]}


def invoice_model(sql="select * from InvoiceHeader h left outer join InvoiceLine l on l.invnumber = h.invnumber"):
    return modeling.compile_model(sql, "sqlite", lambda r: COLS[r], lambda r, c: (KEYS[r], "primary key"))


@pytest.fixture
def invoices():
    c = sqlite3.connect(":memory:")
    c.executescript("""create table InvoiceHeader(InvNumber int, NumberOfLines int, TotalAmount numeric);
        insert into InvoiceHeader values (1,3,10000),(2,2,5000),(3,1,1000);
        create table InvoiceLine(InvNumber int, LineNumber int, LineAmount numeric);
        insert into InvoiceLine values (1,1,8000),(1,2,1500),(1,3,500),(2,1,3000),(2,2,2000),(3,1,1000);""")
    return c


def run(conn, model, dims, measures, **kw):
    return conn.execute(modeling.query_sql(model, "sqlite", dims, measures, **kw)).fetchall()


def test_fields_are_named_table_column():
    m = invoice_model()
    assert [f["name"] for f in m["fields"]] == ["InvoiceHeader_InvNumber", "InvoiceHeader_NumberOfLines", "InvoiceHeader_TotalAmount",
                                               "InvoiceLine_InvNumber", "InvoiceLine_LineNumber", "InvoiceLine_LineAmount"]
    assert {f["name"]: f["kind"] for f in m["fields"]}["InvoiceHeader_TotalAmount"] == "number"
    picked = invoice_model("select h.TotalAmount, l.LineAmount as amount, h.InvNumber * 2 as twice from InvoiceHeader h "
                           "join InvoiceLine l on l.InvNumber = h.InvNumber")
    names = {f["name"]: f for f in picked["fields"]}
    assert list(names)[:3] == ["InvoiceHeader_TotalAmount", "amount", "twice"]
    assert names["InvoiceHeader_InvNumber"]["hidden"] and names["InvoiceLine_LineNumber"]["hidden"]  # row identities come along
    assert names["twice"]["table"] is None


def test_aggregates_count_each_row_of_a_table_once(invoices):
    m = invoice_model()
    sums = [{"field": "InvoiceHeader_TotalAmount", "agg": "sum"}, {"field": "InvoiceLine_LineAmount", "agg": "sum"}]
    # the example: by invoice, the header's total once each (not 30000, 10000, 1000)
    assert run(invoices, m, ["InvoiceHeader_InvNumber"], sums) == [(1, 10000, 10000), (2, 5000, 5000), (3, 1000, 1000)]
    # over everything: 16000 of headers (not 41000), three of them, and 16000 of lines
    assert run(invoices, m, [], sums + [{"field": "InvoiceHeader_InvNumber", "agg": "count"},
                                        {"field": "InvoiceLine_LineNumber", "agg": "count"}]) == [(16000, 16000, 3, 6)]
    # grouped by something of the lines: each header still once per group
    assert run(invoices, m, ["InvoiceLine_LineNumber"], sums[:1]) == [(1, 16000), (2, 15000), (3, 10000)]
    # min, max and count distinct as they are; averages over each header once
    assert run(invoices, m, [], [{"field": "InvoiceHeader_TotalAmount", "agg": "avg"},
                                 {"field": "InvoiceHeader_TotalAmount", "agg": "max"},
                                 {"field": "InvoiceLine_InvNumber", "agg": "count_distinct"}]) == [(16000 / 3, 10000, 3)]
    # filters apply to the joined rows first
    assert run(invoices, m, ["InvoiceHeader_InvNumber"], sums[:1],
               filters=[{"field": "InvoiceLine_LineAmount", "op": ">=", "value": 1500}]) == [(1, 10000), (2, 5000)]
    assert run(invoices, m, ["InvoiceHeader_InvNumber"], sums[:1], order=[{"field": "sum_InvoiceHeader_TotalAmount", "dir": "desc"}],
               filters=[{"field": "InvoiceHeader_InvNumber", "op": "in", "value": "1, 3"}]) == [(1, 10000), (3, 1000)]
    assert run(invoices, m, ["InvoiceHeader_NumberOfLines"], []) == [(1,), (2,), (3,)]  # just the values


def test_what_a_model_cant_be():
    for sql, why in (("select h.InvNumber from InvoiceHeader h group by h.InvNumber", "without GROUP BY"),
                     ("select * from InvoiceHeader h order by 1", "without ORDER BY"),
                     ("select h.InvNumber + 1 from InvoiceHeader h", "a name with AS"),
                     ("select x.y from InvoiceHeader h", "isn't in the model's FROM"),
                     ("select InvNumber from InvoiceHeader h join InvoiceLine l on 1 = 1", "more than one"),
                     ("delete from InvoiceHeader", "one SELECT"),
                     ("select * from (select 1 as a) s", "subquery")):
        with pytest.raises(modeling.ModelError, match=why):
            invoice_model(sql)
    with pytest.raises(modeling.ModelError, match="no column"):
        modeling.query_sql(invoice_model(), "sqlite", ["nope"], [])
    with pytest.raises(modeling.ModelError, match="aggregate is one of"):
        modeling.query_sql(invoice_model(), "sqlite", [], [{"field": "InvoiceHeader_TotalAmount", "agg": "median"}])
    # values in filters are quoted by the SQL writer, never pasted in
    sql = modeling.query_sql(invoice_model(), "sqlite", ["InvoiceHeader_InvNumber"], [],
                             filters=[{"field": "InvoiceHeader_InvNumber", "op": "=", "value": "1'; drop table x; --"}])
    assert "'1''; drop table x; --'" in sql


def test_row_identity():
    assert modeling.row_identity(["ET_id", "a"], ["a"], None) == (["ET_id"], "ET_id")
    assert modeling.row_identity(["a", "b"], ["A"], ["b"]) == (["a"], "natural key")
    assert modeling.row_identity(["a", "b"], None, ["b"]) == (["b"], "primary key")
    assert modeling.row_identity(["a", "b"], None, None) == (["a", "b"], "all columns")


@pytest.fixture
def app(store):
    engine = Engine(store, environ={"EYETABLE_SECRET_KEY": KEY})
    engine.ingest_upload("invoiceheader", "h.csv", HEADER, create=True)
    engine.ingest_upload("invoiceline", "l.csv", LINES, create=True)
    signin = SignIn(TOKEN, allowed=None)
    app = create_app(engine, TOKEN, signin=signin)
    signin.directory.save_user("rita@example.com", "reader", access={"all": True})
    app.state.reader = {"Authorization": "Bearer " + signin.session_for(Person("rita@example.com", "google", None))["session"]}
    return app


def test_saving_and_querying_a_model(app):
    c = TestClient(app)
    r = c.post("/api/models", headers=AUTH, json={"name": "invoices", "sql": MODEL})
    assert r.status_code == 200, r.text
    m = r.json()
    assert m["problem"] is None and m["destination"] == "eyetable"
    assert {t["label"]: t["key_kind"] for t in m["tables"]} == {"invoiceheader": "ET_id", "invoiceline": "ET_id"}
    names = [f["name"] for f in m["fields"]]
    assert "invoiceheader_totalamount" in names and "invoiceline_lineamount" in names and "invoiceheader_ET_id" in names
    assert c.post("/api/models", headers=AUTH, json={"name": "invoices", "sql": MODEL}).status_code == 409
    assert c.post("/api/models", headers=AUTH, json={"name": "invoices", "sql": MODEL, "replace": True}).status_code == 200
    assert c.post("/api/models", headers=AUTH, json={"name": "Bad Name", "sql": MODEL}).status_code == 400
    bad = c.post("/api/models", headers=AUTH, json={"name": "nope", "sql": "select * from nothing_here"})
    assert bad.status_code == 404 and "no table or view named nothing_here" in bad.json()["detail"]
    assert [x["name"] for x in c.get("/api/models", headers=AUTH).json()] == ["invoices"]

    q = c.post("/api/models/invoices/query", headers=AUTH, json={
        "dimensions": ["invoiceheader_invnumber"],
        "measures": [{"field": "invoiceheader_totalamount", "agg": "sum", "as": "total"},
                     {"field": "invoiceline_lineamount", "agg": "sum"}]})
    assert q.status_code == 200, q.text
    body = q.json()
    assert body["columns"] == ["invoiceheader_invnumber", "total", "sum_invoiceline_lineamount"]
    assert [[float(v) for v in row] for row in body["rows"]] == [[1, 10000, 10000], [2, 5000, 5000], [3, 1000, 1000]]
    assert "ROW_NUMBER() OVER" in body["sql"]
    # a reader may query a model (it changes nothing), but not save or drop one
    reader = app.state.reader
    assert c.post("/api/models/invoices/query", headers=reader, json={"measures": [{"field": "invoiceheader_totalamount", "agg": "sum"}]}).json()["rows"] == [[16000]]
    assert c.post("/api/models", headers=reader, json={"name": "x", "sql": MODEL}).status_code == 403
    assert c.delete("/api/models/invoices", headers=reader).status_code == 403
    assert c.delete("/api/models/invoices", headers=AUTH).json() == {"removed": "invoices"}
    assert c.get("/api/models/invoices", headers=AUTH).status_code == 404


PG_URL = os.environ.get("EYETABLE_TEST_DATABASE_URL")


def test_postgres_model():
    if not PG_URL:
        pytest.skip("set EYETABLE_TEST_DATABASE_URL to run the Postgres tests")
    import sqlalchemy as sa
    from eyetable.store import CoreStore

    tag = uuid.uuid4().hex[:8]
    meta, data = f"et_t{tag}_meta", f"et_t{tag}_raw"
    store = CoreStore(PG_URL, meta, data)
    store.init()
    try:
        engine = Engine(store, environ={"EYETABLE_SECRET_KEY": KEY})
        engine.ingest_upload("invoiceheader", "h.csv", HEADER, create=True)
        engine.ingest_upload("invoiceline", "l.csv", LINES, create=True)
        c = TestClient(create_app(engine, TOKEN))
        sql = 'SELECT * FROM invoiceheader h LEFT JOIN invoiceline l ON l.invnumber = h.invnumber'
        assert c.post("/api/models", headers=AUTH, json={"name": "invoices", "sql": sql}).status_code == 200
        r = c.post("/api/models/invoices/query", headers=AUTH, json={
            "dimensions": ["invoiceline_linenumber"], "measures": [{"field": "invoiceheader_totalamount", "agg": "sum"}]}).json()
        assert [[float(v) for v in row] for row in r["rows"]] == [[1, 16000], [2, 15000], [3, 10000]], r
        key = c.post("/api/models/invoices/api", headers=AUTH, json={"enabled": True, "dimensions": ["invoiceheader_invnumber"],
                     "measures": [{"field": "invoiceheader_totalamount", "agg": "sum"}]}).json()["key"]
        page = c.get(f"/api/models/invoices/rows?key={key}").json()
        assert page["row_count"] == 3 and page["next"] is None, page
        assert [float(x["sum_invoiceheader_totalamount"]) for x in page["rows"]] == [10000, 5000, 1000]
    finally:
        store.db.dispose()
        with sa.create_engine(PG_URL).begin() as conn:
            for s in (meta, data, f"{data}_archived"):
                conn.execute(sa.text(f"DROP SCHEMA IF EXISTS {s} CASCADE"))


def test_a_models_selection_as_a_paged_api(store):
    """The API returns what's picked in the model window (grouped, aggregated), never the joined rows."""
    engine = Engine(store, environ={"EYETABLE_SECRET_KEY": KEY})
    engine.ingest_upload("invoiceheader", "h.csv", HEADER, create=True)
    lines = "InvNumber,LineNumber,LineAmount\n" + "".join(f"{1 + i % 3},{i},{i * 10}\n" for i in range(1, 121))
    engine.ingest_upload("invoiceline", "l.csv", lines.encode(), create=True)
    signin = SignIn(TOKEN, allowed=None)
    app = create_app(engine, TOKEN, signin=signin)
    signin.directory.save_user("rita@example.com", "reader", access={"all": True})
    reader = {"Authorization": "Bearer " + signin.session_for(Person("rita@example.com", "google", None))["session"]}
    c = TestClient(app)
    m = c.post("/api/models", headers=AUTH, json={"name": "invoices", "sql": MODEL}).json()
    assert m["api"] == {"enabled": False, "path": "/api/models/invoices/rows", "page_size": 50, "query": None}
    assert c.get("/api/models/invoices/rows?key=guess").status_code == 401  # off: no key opens it
    assert c.get("/api/models/invoices/rows").status_code == 401  # nor nothing at all
    nothing = c.post("/api/models/invoices/api", headers=AUTH, json={"enabled": True})
    assert nothing.status_code == 400 and "pick what the API returns" in nothing.json()["detail"]
    bad = c.post("/api/models/invoices/api", headers=AUTH, json={"enabled": True, "dimensions": ["nope"]})
    assert bad.status_code == 400 and "no column nope" in bad.json()["detail"]

    # by invoice: each header's total once (10000, 5000, 1000), and its lines added up
    by_invoice = {"enabled": True, "dimensions": ["invoiceheader_invnumber"],
                  "measures": [{"field": "invoiceheader_totalamount", "agg": "sum", "as": "total"},
                               {"field": "invoiceline_lineamount", "agg": "sum"}]}
    on = c.post("/api/models/invoices/api", headers=AUTH, json=by_invoice).json()
    key = on["key"]
    assert on["enabled"] and len(key) >= 32 and on["query"]["dimensions"] == ["invoiceheader_invnumber"]
    assert "key" not in c.get("/api/models/invoices", headers=reader).json()["api"]  # a reader doesn't see it
    assert c.post("/api/models/invoices/api", headers=reader, json={"enabled": False}).status_code == 403
    r = c.get(f"/api/models/invoices/rows?key={key}").json()
    assert r["columns"] == ["invoiceheader_invnumber", "total", "sum_invoiceline_lineamount"]
    assert r["grouped_by"] == ["invoiceheader_invnumber"] and r["next"] is None and r["row_count"] == 3
    assert [(x["invoiceheader_invnumber"], float(x["total"])) for x in r["rows"]] == [(1, 10000), (2, 5000), (3, 1000)]
    assert sum(float(x["sum_invoiceline_lineamount"]) for x in r["rows"]) == sum(i * 10 for i in range(1, 121))

    # 120 groups: pages of 50, each with a link to the next
    per_line = {"enabled": True, "dimensions": ["invoiceline_linenumber"], "measures": [{"field": "invoiceheader_totalamount", "agg": "sum"}]}
    assert c.post("/api/models/invoices/api", headers=AUTH, json=per_line).json()["key"] == key  # same key, new selection
    p1 = c.get(f"/api/models/invoices/rows?key={key}").json()
    assert (p1["page"], p1["row_count"], p1["from_row"], p1["to_row"], p1["previous"]) == (1, 50, 1, 50, None)
    assert p1["next"].endswith(f"/api/models/invoices/rows?key={key}&page=2") and p1["next"].startswith("http")
    assert p1["columns"] == ["invoiceline_linenumber", "sum_invoiceheader_totalamount"]  # no joined-row columns
    p3 = c.get(p1["next"].replace("page=2", "page=3")).json()
    assert (p3["row_count"], p3["from_row"], p3["to_row"], p3["next"]) == (20, 101, 120, None)
    assert p3["previous"].endswith("page=2")
    seen = [x["invoiceline_linenumber"] for p in (1, 2, 3) for x in c.get(f"/api/models/invoices/rows?key={key}&page={p}").json()["rows"]]
    assert seen == list(range(1, 121))  # every group once, in order, across the pages
    assert c.get(f"/api/models/invoices/rows?key={key}&page=9").json()["rows"] == []
    assert c.get(f"/api/models/invoices/rows?key={key}&page=0").status_code == 400
    assert c.get("/api/models/invoices/rows", headers=AUTH).json()["row_count"] == 50  # the API token works too
    # a single number when nothing is grouped
    c.post("/api/models/invoices/api", headers=AUTH, json={"enabled": True, "measures": [{"field": "invoiceheader_totalamount", "agg": "sum"}]})
    assert [float(v) for v in c.get(f"/api/models/invoices/rows?key={key}").json()["rows"][0].values()] == [16000]

    # saving the model again keeps its API; a new key ends the old URL; off ends it too
    c.post("/api/models", headers=AUTH, json={"name": "invoices", "sql": MODEL, "replace": True})
    assert c.get(f"/api/models/invoices/rows?key={key}").status_code == 200
    new = c.post("/api/models/invoices/api", headers=AUTH, json={"enabled": True, "new_key": True}).json()["key"]
    assert new != key and c.get(f"/api/models/invoices/rows?key={key}").status_code == 401
    c.post("/api/models/invoices/api", headers=AUTH, json={"enabled": False})
    assert c.get(f"/api/models/invoices/rows?key={new}").status_code == 401


def test_pages_in_sql_servers_words():
    sql = modeling.query_page_sql(invoice_model(), "mssql", ["InvoiceHeader_InvNumber"],
                                  [{"field": "InvoiceHeader_TotalAmount", "agg": "sum"}], 3)
    assert "ROW_NUMBER() OVER (ORDER BY" in sql and "[__row] > 100 AND [__row] <= 151" in sql and "FETCH" not in sql
    assert "GROUP BY [InvoiceHeader_InvNumber]" in sql
