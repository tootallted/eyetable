"""The query window's Functions (functions.py): as_of and the like, with an example to run."""

import datetime as dt
import os
import uuid

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from eyetable import functions
from eyetable.api import create_app
from eyetable.engine import Engine

TOKEN = "test-token-0123456789"
PG_URL = os.environ.get("EYETABLE_TEST_DATABASE_URL")


def test_arguments_and_examples():
    assert functions._split_args("_table anyelement, _at timestamp without time zone") == [
        ("_table", "anyelement"), ("_at", "timestamp without time zone")]
    assert functions._split_args("integer, text") == [("", "integer"), ("", "text")]
    assert functions._split_args("") == []
    assert functions._placeholder("_table", "anyelement", "parts__data", "2026-12-01", False) == "NULL::parts__data"
    assert functions._placeholder("_at", "timestamp without time zone", None, "2026-12-01", False) == "'2026-12-01'"
    assert functions._placeholder("@at", "datetime2", None, "2026-12-01", True) == "'2026-12-01'"
    tables = [{"table": "a", "columns": [{"name": "id"}]},
              {"table": "b_current", "view_of": "b", "columns": [{"name": "ET_isCurrent"}]},
              {"table": "b", "columns": [{"name": "ET_isCurrent"}]}]
    assert functions.history_table(tables) == "b"


def test_sqlite_has_none(store):
    app = create_app(Engine(store), TOKEN)
    r = TestClient(app).get("/api/schema", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json()["functions"] == []


def test_postgres_functions():
    if not PG_URL:
        pytest.skip("set EYETABLE_TEST_DATABASE_URL to run the Postgres tests")
    tag = uuid.uuid4().hex[:8]
    data, views = f"et_t{tag}_raw", f"et_t{tag}_views"
    db = sa.create_engine(PG_URL)
    try:
        with db.begin() as conn:
            for s in (data, views):
                conn.execute(sa.text(f"CREATE SCHEMA {s}"))
            conn.execute(sa.text(f"CREATE TABLE {data}.parts (id int, \"ET_isCurrent\" smallint)"))
            conn.execute(sa.text(f"INSERT INTO {data}.parts VALUES (1, 1)"))
            conn.execute(sa.text(f"CREATE FUNCTION {views}.as_of(_table anyelement, _at timestamp) RETURNS SETOF anyelement "
                                 f"LANGUAGE sql STABLE AS $$ SELECT NULL::{data}.parts WHERE false $$"))
            conn.execute(sa.text(f"CREATE FUNCTION {data}.twice(n integer) RETURNS integer LANGUAGE sql AS $$ SELECT n * 2 $$"))
            conn.execute(sa.text(f"COMMENT ON FUNCTION {data}.twice(integer) IS 'Twice a number'"))
            conn.execute(sa.text(f"CREATE PROCEDURE {data}.not_listed() LANGUAGE sql AS $$ SELECT 1 $$"))
        got = functions.listed(db, [data, views], path=[data, views], sample_table="parts", today=dt.date(2026, 12, 1))
        assert [f["ref"] for f in got] == ["as_of", "twice"]  # procedures aren't functions
        as_of, twice = got
        assert as_of["table_valued"] and as_of["example"] == "SELECT * FROM as_of(NULL::parts, '2026-12-01');"
        assert twice["example"] == "SELECT twice(0);" and twice["comment"] == "Twice a number" and not twice["table_valued"]
        assert functions.listed(db, [data], path=[])[0]["ref"] == f"{data}.twice"  # off the path: schema.name
        with db.begin() as conn:
            conn.execute(sa.text(f"SET LOCAL search_path TO {data}, {views}"))
            assert conn.execute(sa.text(twice["example"].rstrip(";"))).scalar() == 0
            conn.execute(sa.text(as_of["example"].rstrip(";"))).all()
    finally:
        with db.begin() as conn:
            for s in (data, views):
                conn.execute(sa.text(f"DROP SCHEMA IF EXISTS {s} CASCADE"))
