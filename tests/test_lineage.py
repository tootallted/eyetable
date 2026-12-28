"""Where a column comes from (lineage.py)."""

import os
import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.signin import Person, SignIn

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def app(store):
    signin = SignIn(TOKEN, allowed=None)
    engine = Engine(store)
    app = create_app(engine, TOKEN, signin=signin)
    app.state.test_engine = engine
    app.state.test_signin = signin
    return app


@pytest.fixture
def client(app):
    c = TestClient(app)
    for name, content in (("orders", b"Order ID,Total Amount,Cust\n1,10,5\n2,20,6\n"), ("buyers", b"cust,Name\n5,Ann\n6,Bo\n")):
        r = c.post(f"/api/sources/{name}/uploads", files={"file": (f"{name}.csv", content)}, data={"create": "true"}, headers=AUTH)
        assert r.status_code < 300, r.text
    return c


def table(client, name):
    return next(s["table"] for s in client.get("/api/sources", headers=AUTH).json() if s["name"] == name)


def view(store, name, sql):
    with store.db.begin() as conn:
        conn.execute(sa.text(f"CREATE VIEW {name} AS {sql}"))


def ask(client, headers=AUTH, status=200, **params):
    r = client.get("/api/lineage", params=params, headers=headers)
    assert r.status_code == status, r.text
    return r.json().get("text")


def shape(text):
    """The text without when it last loaded or which schema, which vary."""
    import re

    return re.sub(r", last on [^)]*", "", text)


def test_a_loaded_column_and_its_current_view(client, store):
    t = table(client, "orders")
    col = next(c["name"] for c in store.columns(t) if "otal" in c["name"])
    text = shape(ask(client, table=f"{t}_current", column=col))
    lines = text.splitlines()
    assert lines[0].startswith(f"{col} in ") and lines[0].endswith("comes from:")
    assert lines[2] == "orders: file orders.csv, column Total Amount"
    assert lines[3].startswith("  -> ") and lines[3].endswith(f"{t}, column {col} (loaded by orders)")
    assert lines[4].startswith("      -> ") and lines[4].endswith(f"{t}_current, column {col} (its current rows)")
    assert ask(client, table="orders", column=col.upper()).startswith(f"{col} in ")  # by the source's name; any capitals


def test_views_on_views_with_a_calculation_and_two_beginnings(client, store):
    o, c = table(client, "orders"), table(client, "buyers")
    amount = next(x["name"] for x in store.columns(o) if "otal" in x["name"])
    view(store, "v_first", f'WITH big AS (SELECT "{amount}" AS amt, cust FROM {o}) SELECT b.amt * 2 AS twice, c.name FROM big b JOIN {c} c ON c.cust = b.cust')
    view(store, "v_second", "SELECT name || '-' || twice AS label, 1 AS one FROM v_first")
    text = shape(ask(client, table="v_second", column="label"))
    assert text.count("orders: file orders.csv, column Total Amount") == 1
    assert text.count("buyers: file buyers.csv, column Name") == 1
    assert "\n1. " in text and "\n2. " in text
    assert "column twice (view, worked out: " in text and "* 2" in text
    assert "column label (view, worked out: " in text
    assert "from no table's column" in ask(client, table="v_second", column="one")
    every = ask(client, table="v_second")
    assert "label in " in every and "one in " in every


def test_eyetable_columns_and_tables_nobody_loads(client, store):
    assert "added by eyetable" in ask(client, table="orders", column="ET_timestamp")
    with store.db.begin() as conn:
        conn.execute(sa.text("CREATE TABLE byhand (x int)"))
    assert "a table no source loads" in ask(client, table="byhand", column="x")


def test_a_union_follows_both_sides(client, store):
    o, c = table(client, "orders"), table(client, "buyers")
    view(store, "v_both", f"SELECT cust AS who FROM {o} UNION ALL SELECT cust FROM {c}")
    text = ask(client, table="v_both", column="who")
    assert "file orders.csv, column Cust" in text and "file buyers.csv, column cust" in text


def test_joins_in_brackets_and_what_cannot_be_followed(client, store):
    o, c = table(client, "orders"), table(client, "buyers")
    view(store, "v_br", f"SELECT b.name, j.value AS item FROM ({o} o JOIN {c} b ON b.cust = o.cust), json_each('[1]') j")
    assert "file buyers.csv, column Name" in ask(client, table="v_br", column="name")
    assert "couldn't be followed" in ask(client, table="v_br", column="item")  # said, not called sourceless


def test_a_models_columns(client, store):
    sql = "select o.cust, c.name as who, o.cust * 2 as twice from orders o join buyers c on c.cust = o.cust"
    r = client.post("/api/models", json={"name": "m", "sql": sql}, headers=AUTH)
    assert r.status_code == 200, r.text
    assert "buyers: file buyers.csv, column Name" in ask(client, model="m", column="who")
    twice = ask(client, model="m", column="twice")
    assert "model m, column twice (worked out: " in twice and "file orders.csv, column Cust" in twice
    assert "twice in model m" in ask(client, model="m")
    ask(client, model="m", column="nope", status=404)


def test_what_is_not_there(client):
    ask(client, table="nope", status=404)
    ask(client, table="orders", column="nope", status=404)
    ask(client, status=400)
    ask(client, model="nope", status=404)
    for own in ("sources", "audit_log", "users"):
        ask(client, table=own, status=404)


def test_only_what_someone_may_see(app, client, store):
    for name in ("orders", "buyers"):
        client.put(f"/api/sources/{name}/tags", json={"tags": [name]}, headers=AUTH)
    app.state.test_signin.directory.save_user("lim@acme.com", "reader", access={"tags": ["orders"]})
    lim = {"Authorization": f"Bearer {app.state.test_signin.session_for(Person('lim@acme.com', 'google', None))['session']}"}
    o, c = table(client, "orders"), table(client, "buyers")
    view(store, "v_mixed", f"SELECT o.cust, c.name FROM {o} o JOIN {c} c ON c.cust = o.cust")
    client.post("/api/models", json={"name": "m", "sql": "select o.cust, c.name from orders o join buyers c on c.cust = o.cust"}, headers=AUTH)
    assert "orders.csv" in ask(client, headers=lim, table=o)
    for hidden in ({"table": c}, {"table": "buyers"}, {"table": "v_mixed"}, {"model": "m"}):
        ask(client, headers=lim, status=404, **hidden)


def test_a_database_sources_table_and_heading(app, client, store, tmp_path):
    import sqlite3

    theirs = tmp_path / "erp.db"
    with sqlite3.connect(theirs) as db:
        db.executescript('create table "Sales Lines"("Line Amount" int, id int); insert into "Sales Lines" values (5, 1);')
    app.state.test_engine.load_db_objects(f"sqlite:///{theirs.as_posix()}", [{"schema": "main", "name": "Sales Lines", "kind": "table", "source": "erp"}])
    t = table(client, "erp")
    col = next(c["name"] for c in store.columns(t) if "mount" in c["name"])
    text = ask(client, table=t, column=col)
    assert "Sales Lines, column Line Amount" in text and "(loaded by erp, last on " in text


PG = os.environ.get("EYETABLE_TEST_DATABASE_URL")


@pytest.mark.skipif(not PG, reason="set EYETABLE_TEST_DATABASE_URL to a Postgres database")
def test_on_postgres(tmp_path):
    """The schemas, quotes and rewritten view SQL of a real Postgres."""
    from eyetable.store import CoreStore

    n = uuid.uuid4().hex[:8]
    store = CoreStore(PG, data_schema=f"d_{n}", meta_schema=f"m_{n}")
    try:
        store.init()
        client = TestClient(create_app(Engine(store), TOKEN, signin=SignIn(TOKEN, allowed=None)))
        for name, content in (("orders", b"Order ID,Total Amount,Cust\n1,10,5\n"), ("buyers", b"cust,Name\n5,Ann\n")):
            assert client.post(f"/api/sources/{name}/uploads", files={"file": (f"{name}.csv", content)}, data={"create": "true"},
                               headers=AUTH).status_code < 300
        o, c = table(client, "orders"), table(client, "buyers")
        amount = next(x["name"] for x in store.columns(o) if "otal" in x["name"])
        with store.db.begin() as conn:
            conn.execute(sa.text(f"CREATE SCHEMA v_{n}"))
            conn.execute(sa.text(f'CREATE VIEW v_{n}."Big One" AS SELECT b."Name", sum(o."{amount}") AS "Total" FROM d_{n}.{o}_current o '
                                 f'JOIN d_{n}.{c} b ON b.cust = o."Cust" GROUP BY b."Name"'
                                 if "Cust" in [x["name"] for x in store.columns(o)] else
                                 f'CREATE VIEW v_{n}."Big One" AS SELECT b.name AS "Name", sum(o.{amount}) AS "Total" FROM d_{n}.{o}_current o '
                                 f'JOIN d_{n}.{c} b ON b.cust = o.cust GROUP BY b.name'))
        text = ask(client, table=f"v_{n}.Big One", column="Total")
        print(text)
        lines = shape(text).splitlines()
        assert lines[2] == "orders: file orders.csv, column Total Amount"
        assert lines[3] == f"  -> d_{n}.{o}, column {amount} (loaded by orders)"
        assert lines[4] == f"      -> d_{n}.{o}_current, column {amount} (its current rows)"
        assert lines[5].startswith(f"          -> v_{n}.Big One, column Total (view, worked out: SUM(")
        assert "buyers.csv, column Name" in ask(client, table=f"v_{n}.Big One", column="Name")
        ask(client, table=f"m_{n}.sources", status=404)
        ask(client, table=f"m_{n}.audit_log", status=404)
        r = client.get("/api/audit", headers=AUTH, params={"text": "buyers"}).json()
        assert [e["action"] for e in r["entries"]] == ["Loaded a file into buyers"]
    finally:
        with store.db.begin() as conn:
            for s in ("d", "m", "v"):
                conn.execute(sa.text(f"DROP SCHEMA IF EXISTS {s}_{n} CASCADE"))
