"""Loading a table that other views are built on (Postgres): in place, keeping its columns.

Runs only with EYETABLE_TEST_DATABASE_URL set (a role that may create schemas); uses throwaway schemas.
"""

import os
import uuid

import pytest
import sqlalchemy as sa

from eyetable import keys
from eyetable.engine import Engine
from eyetable.store import CoreStore

PG_URL = os.environ.get("EYETABLE_TEST_DATABASE_URL")


@pytest.fixture
def pg():
    if not PG_URL:
        pytest.skip("set EYETABLE_TEST_DATABASE_URL to run the Postgres tests")
    tag = uuid.uuid4().hex[:8]
    meta, data, views = f"et_t{tag}_meta", f"et_t{tag}_raw", f"et_t{tag}_views"
    store = CoreStore(PG_URL, meta, data)
    store.init()
    with store.db.begin() as conn:
        conn.execute(sa.text(f"CREATE SCHEMA {views}"))
    try:
        yield store, data, views
    finally:
        with store.db.begin() as conn:
            for s in (meta, data, views, f"{data}_archived"):
                conn.execute(sa.text(f"DROP SCHEMA IF EXISTS {s} CASCADE"))


def rows(store, sql):
    with store.db.connect() as conn:
        return [tuple(r) for r in conn.execute(sa.text(sql)).all()]


def test_a_full_load_refills_a_table_a_view_is_built_on(pg):
    store, data, views = pg
    engine = Engine(store)
    engine.ingest_upload("parts", "p.csv", b"name,qty,colour\nbolt,4,red\nnut,9,blue\n", create=True)
    with store.db.begin() as conn:  # a user's view on the _current view, and one on the table itself
        conn.execute(sa.text(f"CREATE VIEW {views}.big AS SELECT name, qty, colour FROM {data}.parts__data_current WHERE qty > 5"))
        conn.execute(sa.text(f"CREATE VIEW {views}.names AS SELECT name FROM {data}.parts__data"))
    assert store.dependent_views("parts__data") == [f"{views}.big", f"{views}.names"]

    # colour is gone from the source, size is new
    r = engine.ingest_upload("parts", "p.csv", b"name,qty,size\nbolt,4,S\nnut,12,M\nwasher,7,L\n", mode="replace")
    assert r.status == "succeeded", r.error
    assert "warning: colour is no longer in the source, so it was kept" in r.note
    assert f"{views}.big" in r.note and "loaded as NULL" in r.note
    assert rows(store, f"SELECT name, qty, colour FROM {views}.big ORDER BY name") == [("nut", 12, None), ("washer", 7, None)]
    assert rows(store, f"SELECT name FROM {views}.names ORDER BY name") == [("bolt",), ("nut",), ("washer",)]
    assert rows(store, f'SELECT "ET_id", name, size FROM {data}.parts__data_current ORDER BY 1') == [
        (1, "bolt", "S"), (2, "nut", "M"), (3, "washer", "L")]  # the new column reaches the _current view; ET_id restarts


def test_a_history_table_with_a_view_on_it_merges_and_keeps_the_view(pg):
    store, data, views = pg
    engine = Engine(store)
    engine.ingest_upload("parts", "p.csv", b"id,name,colour\n1,bolt,red\n2,nut,blue\n", create=True)
    keys.choose_key(store, "parts__data", ["id"])
    engine.ingest_upload("parts", "p.csv", b"id,name,colour\n1,bolt,red\n2,nut,blue\n", mode="replace")
    with store.db.begin() as conn:
        conn.execute(sa.text(f"CREATE VIEW {views}.colours AS SELECT id, colour FROM {data}.parts__data_current"))
    r = engine.ingest_upload("parts", "p.csv", b"id,name\n1,BOLT\n3,washer\n", mode="replace")
    assert r.status == "succeeded", r.error
    assert "history: 1 new, 1 changed, 0 unchanged" in r.note and "warning: colour is no longer in the source" in r.note
    assert rows(store, f"SELECT id, colour FROM {views}.colours ORDER BY id") == [(1, None), (3, None)]  # 2 is gone from the source


def oid(store, table):
    return rows(store, f"SELECT to_regclass('{table}')::oid")[0][0]


def test_without_views_on_it_a_table_is_altered_not_swapped(pg):
    store, data, views = pg
    engine = Engine(store)
    engine.ingest_upload("parts", "p.csv", b"name,colour,qty\nbolt,red,4\n", create=True)
    before = oid(store, f"{data}.parts__data")
    r = engine.ingest_upload("parts", "p.csv", b"name,qty\nnut,2.5\n", mode="replace")
    assert r.status == "succeeded", r.error
    assert "colour is no longer in the source, so it was dropped from parts__data" in r.note
    assert oid(store, f"{data}.parts__data") == before  # the same table: truncated and refilled, never dropped
    assert [c["name"] for c in store.columns("parts__data") if not c["name"].startswith("ET_")] == ["name", "qty"]  # colour dropped
    assert rows(store, f'SELECT "ET_id", name, qty FROM {data}.parts__data') == [(1, "nut", 2.5)]  # qty widened by ALTER


def test_values_that_dont_fit_a_column_a_view_uses_hold_the_load(pg):
    """The type can't change while a view uses the column: the table stays as it was, with what to do."""
    store, data, views = pg
    engine = Engine(store)
    engine.ingest_upload("parts", "p.csv", b"name,qty\nbolt,4\nnut,9\n", create=True)
    with store.db.begin() as conn:
        conn.execute(sa.text(f"CREATE VIEW {views}.big AS SELECT name, qty FROM {data}.parts__data"))
    for mode in ("replace", "append"):
        r = engine.ingest_upload("parts", "p.csv", b"name,qty\nbolt,lots\n", mode=mode)
        assert r.status == "held" and r.error is None, r
        assert "qty (bigint in the table, text now)" in r.note and f"{views}.big" in r.note
        assert rows(store, f"SELECT name, qty FROM {views}.big ORDER BY name") == [("bolt", 4), ("nut", 9)]
    assert store.get_run(r.run_id).status == "held"
    assert [w["kind"] for w in store.table_warnings()["parts__data"]] == ["held"]
    assert engine.ingest_upload("parts", "p.csv", b"name,qty\nbolt,5\n", mode="replace").status == "succeeded"
    assert "parts__data" not in store.table_warnings()  # it's over


def test_a_history_tables_column_widens(pg):
    store, data, _ = pg
    engine = Engine(store)
    engine.ingest_upload("parts", "p.csv", b"id,qty\n1,4\n2,9\n", create=True)
    keys.choose_key(store, "parts__data", ["id"])
    engine.ingest_upload("parts", "p.csv", b"id,qty\n1,4\n2,9\n", mode="replace")
    r = engine.ingest_upload("parts", "p.csv", b"id,qty\n1,4\n2,lots\n", mode="replace")
    assert r.status == "succeeded", r.error
    assert rows(store, f"SELECT id, qty FROM {data}.parts__data_current ORDER BY id") == [(1, "4"), (2, "lots")]
    assert "qty was a number column and now comes as text" in r.note


def test_a_view_on_the_tables_row_type_doesnt_stop_a_reload(pg):
    # as_of(NULL::<table>, ...) in a saved view depends only on the table's row type, not on the table
    store, data, views = pg
    engine = Engine(store)
    engine.ingest_upload("app", "a.csv", b"setting,value\nrate,1\n", create=True)
    with store.db.begin() as conn:
        conn.execute(sa.text(f"CREATE VIEW {views}.pct WITH (security_invoker = true) AS "
                             f"SELECT pg_typeof(NULL::{data}.app__data)::text AS t"))
    assert store.dependent_views("app__data") == [f"{views}.pct"]
    r = engine.ingest_upload("app", "a.csv", b"setting,value\nrate,2\nfee,3\n", mode="replace")
    assert r.status == "succeeded", r.error
    assert rows(store, f"SELECT setting, value FROM {data}.app__data ORDER BY 1") == [("fee", 3), ("rate", 2)]
    assert rows(store, f"SELECT t FROM {views}.pct") == [(f"{data}.app__data",)]


def test_a_view_eyetable_doesnt_spot_still_survives_a_reload(pg, monkeypatch):
    store, data, views = pg
    engine = Engine(store)
    engine.ingest_upload("app", "a.csv", b"setting,value,note\nrate,1,x\n", create=True)
    with store.db.begin() as conn:
        conn.execute(sa.text(f"CREATE VIEW {views}.notes AS SELECT setting, note, value FROM {data}.app__data"))
    monkeypatch.setattr(type(store), "dependent_views", lambda self, table: [])
    # note is gone and value now has decimals, but the view needs both as they are: kept and cast, with warnings
    r = engine.ingest_upload("app", "a.csv", b"setting,value\nrate,2\n", mode="replace")
    assert r.status == "succeeded", r.error
    assert "note is no longer in the source" in r.note
    assert rows(store, f"SELECT setting, note, value FROM {views}.notes") == [("rate", None, 2)]
    r = engine.ingest_upload("app", "a.csv", b"setting,value\nrate,2.4\n", mode="replace")
    assert r.status == "succeeded", r.error
    assert "value in" in r.note and "couldn't be changed" in r.note
