"""History tables: loads merge by the natural key, keeping every version of each row."""

import datetime as dt
import sqlite3

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eyetable import keys
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.store import FOREVER

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
KEY = Fernet.generate_key().decode()


def versions(store, table="crm__data"):
    return [(r["id"], r["name"], r["ET_isCurrent"], r["ET_todate"] == FOREVER) for r in store.read_table(table)]


@pytest.fixture
def crm(tmp_path):
    path = tmp_path / "crm.db"
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE accounts (id INTEGER, name TEXT, city TEXT);"
                       "INSERT INTO accounts VALUES (1, 'Ada', 'London'), (2, 'Grace', 'Arlington');")
    conn.commit()
    conn.close()
    return path


def source_sql(path, sql):
    conn = sqlite3.connect(path)
    conn.executescript(sql)
    conn.commit()
    conn.close()


@pytest.fixture
def engine(store, crm):
    engine = Engine(store, environ={"EYETABLE_SECRET_KEY": KEY})
    engine.load_db_objects(f"sqlite:///{crm.as_posix()}", [{"schema": "main", "name": "accounts", "kind": "table", "source": "crm"}])
    return engine


def test_saving_a_natural_key_keeps_history(engine, store):
    with pytest.raises(keys.KeyProblem, match="natural key first"):
        keys.choose_history(store, "crm__data", True)
    assert keys.choose_key(store, "crm__data", ["id"])["history"] is True  # on by itself
    assert keys.choose_history(store, "crm__data", True)["history"] is True
    with pytest.raises(keys.KeyProblem, match="clear the natural key to stop it"):
        keys.choose_history(store, "crm__data", False)
    with pytest.raises(keys.KeyProblem, match="clear the natural key first"):
        keys.choose_key(store, "crm__data", ["name"])
    assert keys.clear_key(store, "crm__data")["history"] is False  # clearing the key stops it
    assert keys.choose_key(store, "crm__data", ["name"])["history"] is True


def test_full_loads_merge_new_and_changed_rows_and_keep_old_versions(engine, store, crm):
    keys.choose_key(store, "crm__data", ["id"])
    keys.choose_history(store, "crm__data", True)

    # turning it on: the next load makes today's rows the first versions (nothing changed yet)
    [r] = engine.reload_source("crm")
    assert r.status == "succeeded", r.error
    assert r.note == "history: 0 new, 0 changed, 2 unchanged"
    assert versions(store) == [(1, "Ada", 1, True), (2, "Grace", 1, True)]
    first = store.read_table("crm__data")[0]
    assert isinstance(first["ET_fromdate"], dt.datetime) and first["ET_todate"] == dt.datetime(9999, 12, 31)

    # a change to Ada, a new account, Grace unchanged
    source_sql(crm, "UPDATE accounts SET city = 'Paris' WHERE id = 1; INSERT INTO accounts VALUES (3, 'Linus', 'Helsinki');")
    [r] = engine.reload_source("crm")
    assert r.note == "history: 1 new, 1 changed, 1 unchanged"
    rows = store.read_table("crm__data")
    assert [(x["id"], x["city"], x["ET_isCurrent"]) for x in rows] == [
        (1, "London", 0), (2, "Arlington", 1), (1, "Paris", 1), (3, "Helsinki", 1)]
    old, new = rows[0], rows[2]
    assert old["ET_todate"] == new["ET_fromdate"] and old["ET_todate"] != FOREVER and new["ET_todate"] == FOREVER
    assert old["ET_fromdate"] < old["ET_todate"] or old["ET_fromdate"] == old["ET_todate"]

    # nothing changed: nothing added; a row gone from the source is kept, and flagged
    source_sql(crm, "DELETE FROM accounts WHERE id = 2;")
    [r] = engine.reload_source("crm")
    assert r.note == "history: 0 new, 0 changed, 2 unchanged, 1 deleted in the source"
    assert len(store.read_table("crm__data")) == 4

    # the natural key still holds on the current versions, and a scan sees only those
    info = keys.key_info(store, "crm__data")
    assert info["key_check"]["ok"] and info["history"]
    assert keys.scan(store, "crm__data")["rows"] == 2


def test_the_first_load_of_a_history_table_makes_every_row_current(engine, store):
    keys.choose_key(store, "crm__data", ["id"])
    keys.choose_history(store, "crm__data", True)
    store.drop_table("crm__data")  # dropping a table forgets its settings: set them again for a fresh one
    store.save_table_key("crm__data", ["id"])
    store.set_history("crm__data", True)
    [r] = engine.reload_source("crm")
    assert r.note == "history: 2 new, 0 changed, 0 unchanged"
    assert versions(store) == [(1, "Ada", 1, True), (2, "Grace", 1, True)]


def test_a_load_with_repeated_or_missing_keys_changes_nothing(engine, store, crm):
    keys.choose_key(store, "crm__data", ["id"])
    keys.choose_history(store, "crm__data", True)
    engine.reload_source("crm")
    source_sql(crm, "INSERT INTO accounts VALUES (1, 'Ada again', 'Rome'), (NULL, 'nobody', NULL);")
    [r] = engine.reload_source("crm")
    assert r.status == "failed" and "one row per id" in r.error and "1 value more than once" in r.error
    assert versions(store) == [(1, "Ada", 1, True), (2, "Grace", 1, True)]
    assert not store.table_exists("crm__data__incoming")


def test_incremental_loads_merge_too(engine, store, crm):
    source_sql(crm, "ALTER TABLE accounts ADD COLUMN version INTEGER; UPDATE accounts SET version = 1;")
    engine.reload_source("crm")
    keys.choose_key(store, "crm__data", ["id"])
    store.save_increment("crm__data", "version")
    keys.choose_history(store, "crm__data", True)
    engine.reload_source("crm")  # becomes the first versions
    source_sql(crm, "UPDATE accounts SET city = 'Paris', version = 2 WHERE id = 1;")
    [r] = engine.reload_source("crm", incremental=True)
    assert (r.status, r.mode) == ("succeeded", "incremental")
    assert [(x["id"], x["city"], x["ET_isCurrent"]) for x in store.read_table("crm__data")] == [
        (1, "London", 0), (2, "Arlington", 1), (1, "Paris", 1)]  # the old version kept, not deleted


def test_clearing_the_key_lets_the_next_full_load_replace_the_table(engine, store, crm):
    keys.choose_key(store, "crm__data", ["id"])
    engine.reload_source("crm")
    source_sql(crm, "UPDATE accounts SET city = 'Paris' WHERE id = 1;")
    engine.reload_source("crm")
    assert len(store.read_table("crm__data")) == 3
    keys.clear_key(store, "crm__data")
    engine.reload_source("crm")
    rows = store.read_table("crm__data")
    assert len(rows) == 2 and "ET_isCurrent" not in rows[0]


def test_the_api_and_the_source_flags(engine, store):
    client = TestClient(create_app(engine, TOKEN))
    assert client.put("/api/tables/crm__data/history", headers=AUTH, json={"on": True}).status_code == 400
    r = client.put("/api/tables/crm__data/key", headers=AUTH, json={"columns": ["id"]})
    assert r.status_code == 200 and r.json()["history"] is True
    assert client.put("/api/tables/crm__data/history", headers=AUTH, json={"on": False}).status_code == 400
    [t] = client.get("/api/sources", headers=AUTH).json()[0]["tables"]  # a database source: per table
    assert (t["key"], t["history"], t["incremental"]) == (True, True, None)
    r = client.delete("/api/tables/crm__data/key", headers=AUTH)
    assert r.status_code == 200 and r.json()["history"] is False
    assert client.put("/api/tables/nope__data/history", headers=AUTH, json={"on": True}).status_code == 404


def test_tables_keyed_before_history_was_automatic_get_it(engine, store, crm):
    engine.load_db_objects(f"sqlite:///{crm.as_posix()}", [{"schema": "main", "name": "accounts", "kind": "table", "source": "crm2"}])
    store.save_table_key("crm__data", ["id"])  # saved the old way: a key without history
    store.save_table_key("crm2__data", ["city"])
    source_sql(crm, "INSERT INTO accounts VALUES (3, 'Linus', 'London');")
    engine.reload_source("crm2")  # now two rows share city London: that key no longer holds
    assert keys.keep_history_for_keyed(store) == (["crm__data"], ["crm2__data"])
    assert store.histories() == {"crm__data"}
    assert keys.keep_history_for_keyed(store) == ([], ["crm2__data"])


def test_history_columns_from_before_are_renamed(engine, store, crm):
    keys.choose_key(store, "crm__data", ["id"])
    engine.reload_source("crm")
    q = store.db.dialect.identifier_preparer.quote
    with store.db.begin() as conn:  # put the table back as it was with the old column names
        for old, new in (("ET_active", "ET_isCurrent"), ("ET_fromdt", "ET_fromdate"), ("ET_todt", "ET_todate")):
            conn.execute(sa.text(f"ALTER TABLE {q('crm__data')} RENAME COLUMN {q(new)} TO {q(old)}"))
    assert "ET_active" in store.read_table("crm__data")[0]
    store.init()
    store.init()  # again: nothing left to rename
    source_sql(crm, "UPDATE accounts SET city = 'Paris' WHERE id = 1;")
    [r] = engine.reload_source("crm")
    assert r.note == "history: 0 new, 1 changed, 1 unchanged"
    row = store.read_table("crm__data")[0]
    assert "ET_active" not in row and {"ET_isCurrent", "ET_fromdate", "ET_todate"} <= set(row)
    assert versions(store) == [(1, "Ada", 0, False), (2, "Grace", 1, True), (1, "Ada", 1, True)]


# -- deleted rows: ET_TOMBSTONE ------------------------------------------------------


def tombstones(store, table="crm__data"):
    return [(r["id"], r["city"], r["ET_isCurrent"], r["ET_TOMBSTONE"]) for r in store.read_table(table)]


def test_a_full_load_flags_the_rows_gone_from_the_source(engine, store, crm):
    assert {r["ET_TOMBSTONE"] for r in store.read_table("crm__data")} == {0}  # before there's a key too
    keys.choose_key(store, "crm__data", ["id"])
    engine.reload_source("crm")
    source_sql(crm, "UPDATE accounts SET city = 'New York' WHERE id = 2;")
    engine.reload_source("crm")
    source_sql(crm, "DELETE FROM accounts WHERE id = 2;")
    [r] = engine.reload_source("crm")
    assert r.note == "history: 0 new, 0 changed, 1 unchanged, 1 deleted in the source"
    # only the row's latest version is flagged, and it's closed: no longer current
    assert tombstones(store) == [(1, "London", 1, 0), (2, "Arlington", 0, 0), (2, "New York", 0, 1)]
    gone = store.read_table("crm__data")[-1]
    assert gone["ET_fromdate"] <= gone["ET_todate"] < FOREVER
    with store.db.connect() as conn:
        assert conn.execute(sa.text("SELECT id FROM crm__data_current")).scalars().all() == [1]
    [r] = engine.reload_source("crm")  # already flagged: not counted again
    assert r.note == "history: 0 new, 0 changed, 1 unchanged"

    source_sql(crm, "INSERT INTO accounts VALUES (2, 'Grace', 'New York');")  # back as it was
    [r] = engine.reload_source("crm")
    assert r.note == "history: 0 new, 0 changed, 1 unchanged, 1 back in the source"
    assert tombstones(store) == [(1, "London", 1, 0), (2, "Arlington", 0, 0), (2, "New York", 0, 0), (2, "New York", 1, 0)]


def test_a_deleted_row_that_comes_back_changed_is_no_longer_flagged(engine, store, crm):
    keys.choose_key(store, "crm__data", ["id"])
    source_sql(crm, "DELETE FROM accounts WHERE id = 2;")
    engine.reload_source("crm")  # the first load with a key flags deletes too
    assert tombstones(store) == [(1, "London", 1, 0), (2, "Arlington", 0, 1)]
    source_sql(crm, "INSERT INTO accounts VALUES (2, 'Grace', 'Boston');")
    [r] = engine.reload_source("crm")
    assert r.note == "history: 0 new, 0 changed, 1 unchanged, 1 back in the source"
    assert tombstones(store) == [(1, "London", 1, 0), (2, "Arlington", 0, 0), (2, "Boston", 1, 0)]


def test_incremental_loads_never_flag_but_do_clear(engine, store, crm):
    source_sql(crm, "ALTER TABLE accounts ADD COLUMN version INTEGER; UPDATE accounts SET version = 1;")
    engine.reload_source("crm")
    keys.choose_key(store, "crm__data", ["id"])
    store.save_increment("crm__data", "version")
    source_sql(crm, "DELETE FROM accounts WHERE id = 2; UPDATE accounts SET version = 2;")
    [r] = engine.reload_source("crm", incremental=True)
    assert r.mode == "incremental" and [t[3] for t in tombstones(store)] == [0, 0, 0]
    engine.reload_source("crm")
    assert [t for t in tombstones(store) if t[3]] == [(2, "Arlington", 0, 1)]
    source_sql(crm, "INSERT INTO accounts VALUES (2, 'Grace', 'Arlington', 3);")
    engine.reload_source("crm", incremental=True)
    assert not [t for t in tombstones(store) if t[3]]


def test_an_empty_or_failed_full_load_flags_nothing(engine, store, crm):
    keys.choose_key(store, "crm__data", ["id"])
    engine.reload_source("crm")
    source_sql(crm, "DELETE FROM accounts;")
    [r] = engine.reload_source("crm")
    assert r.status == "held" and r.error is None and "no rows" in r.note
    source_sql(crm, "INSERT INTO accounts VALUES (1, 'Ada', 'Rome'), (1, 'Ada', 'Oslo');")
    [r] = engine.reload_source("crm")
    assert r.status == "failed"
    assert tombstones(store) == [(1, "London", 1, 0), (2, "Arlington", 1, 0)]


def test_a_retry_that_reads_only_the_rest_flags_nothing(engine, store):
    keys.choose_key(store, "crm__data", ["id"])
    engine.reload_source("crm")
    store.write("crm__data", iter([[{"id": 3, "name": "Linus", "city": "Helsinki"}]]), "replace", 9, origin="crm", resume=True)
    assert tombstones(store) == [(1, "London", 1, 0), (2, "Arlington", 1, 0), (3, "Helsinki", 1, 0)]


def test_a_table_built_from_several_files_is_reloaded_without_flagging(store):
    engine = Engine(store, environ={"EYETABLE_SECRET_KEY": KEY})
    engine.ingest_upload("parts", "a.csv", b"id,city\n1,Rome\n2,Oslo\n", create=True)
    engine.ingest_upload("parts", "b.csv", b"id,city\n3,Lima\n", mode="append")
    keys.choose_key(store, "parts__data", ["id"])
    results = engine.reload_source("parts")
    assert [r.status for r in results] == ["succeeded"] * 2 and not any("deleted" in r.note for r in results)
    assert [t[3] for t in tombstones(store, "parts__data")] == [0, 0, 0]
    r = engine.ingest_upload("parts", "c.csv", b"id,city\n1,Rome\n3,Lima\n", mode="replace")  # the whole table again
    assert "1 deleted in the source" in r.note
    assert tombstones(store, "parts__data") == [(1, "Rome", 1, 0), (2, "Oslo", 0, 1), (3, "Lima", 1, 0)]


def test_tables_made_before_tombstones_get_the_column(engine, store, crm):
    keys.choose_key(store, "crm__data", ["id"])
    engine.reload_source("crm")

    def drop_column():
        store.drop_current_view("crm__data")
        with store.db.begin() as conn:
            conn.execute(sa.text(f'ALTER TABLE {store.qualified("crm__data")} DROP COLUMN "ET_TOMBSTONE"'))

    drop_column()
    source_sql(crm, "DELETE FROM accounts WHERE id = 2;")
    [r] = engine.reload_source("crm")
    assert r.status == "succeeded", r.error
    assert tombstones(store) == [(1, "London", 1, 0), (2, "Arlington", 0, 1)]
    keys.clear_key(store, "crm__data")
    drop_column()
    store.write("crm__data", iter([[{"id": 4, "name": "Alan", "city": "Leeds"}]]), "append", 9, origin="crm")
    assert [t[3] for t in tombstones(store)] == [0, 0, 0]


def test_a_source_column_named_like_the_tombstone_is_kept_apart(store):
    store.write("t__data", iter([[{"id": 1, "et_tombstone": "x"}]]), "replace", 1, origin="t")
    [row] = store.read_table("t__data")
    assert row["et_tombstone_src"] == "x" and row["ET_TOMBSTONE"] == 0
