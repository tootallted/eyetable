"""What changed since a table's last load: schema drift, loads that look wrong, and who's told (drift.py)."""

import random

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient

from eyetable import drift, keys, notify
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.groups import GroupRunner

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
T = "orders__data"
CITIES, STATES = ["Austin", "Boston", "Chicago", "Denver", "Eugene"], ["Texas", "Maine", "Ohio", "Utah", "Iowa"]


def csv(rows=200, head="id,city,state,amount,ordered", seed=1, start=1, order=(0, 1, 2, 3, 4), scale=1):
    rnd = random.Random(seed)
    out = [head]
    for i in range(start, start + rows):
        c = rnd.randrange(5)
        row = [str(i), CITIES[c], STATES[rnd.randrange(5)], f"{rnd.uniform(50, 500) * scale:.2f}", f"2026-0{rnd.randrange(1, 9)}-1{rnd.randrange(10)}"]
        out.append(",".join(row[j] for j in order))
    return "\n".join(out).encode()


@pytest.fixture
def engine(store):
    return Engine(store)


def load(engine, content, mode="replace", create=False):
    r = engine.ingest_upload("orders", "orders.csv", content, mode=mode, create=create)
    assert r.error is None, r.error
    return r


def values(store, sql):
    with store.db.connect() as conn:
        return [tuple(r) for r in conn.execute(sa.text(sql)).all()]


# -- the usual: nothing to say -----------------------------------------------------------


def test_ordinary_loads_say_nothing(store, engine):
    assert load(engine, csv(), create=True).warnings == []
    for seed, rows in ((2, 210), (3, 150), (4, 390)):  # other rows, other values, some more or fewer
        assert load(engine, csv(rows, seed=seed, start=seed * 1000)).warnings == []
    assert load(engine, csv(3, seed=9, start=9000), mode="append").warnings == []
    assert store.table_warnings() == {} and store.get_run(5).warnings is None


def test_columns_in_another_order_with_their_headings_are_fine(store, engine):
    load(engine, csv(), create=True)
    assert load(engine, csv(head="state,city,id,ordered,amount", order=(2, 1, 0, 4, 3))).warnings == []


# -- schema drift -------------------------------------------------------------------------


def test_columns_that_come_go_and_change_names(store, engine):
    load(engine, csv(), create=True)
    [renamed] = load(engine, csv(head="id,town,state,amount,ordered")).warnings
    assert "city looks like it was renamed to town" in renamed and "Point anything that uses city at town" in renamed
    gone, new = load(engine, b"\n".join(l.rsplit(b",", 1)[0] + (b",note" if i == 0 else b",hello there")
                                       for i, l in enumerate(csv(head="id,town,state,amount,ordered").split(b"\n")))).warnings
    assert "ordered is no longer in the source, so it was dropped from orders__data" in gone
    assert "note is new in the source" in new and "Nothing to do" in new
    # said once per change, but kept on the table until someone has seen them
    again = load(engine, b"\n".join(l.rsplit(b",", 1)[0] + (b",note" if i == 0 else b",hello there")
                                    for i, l in enumerate(csv(head="id,town,state,amount,ordered").split(b"\n"))))
    assert again.warnings == [] and len(store.table_warnings()[T]) == 3
    engine.expect(T)
    assert store.table_warnings() == {}


def test_a_few_odd_values_that_turn_numbers_into_text(store, engine):
    load(engine, csv(), create=True)
    lines = csv().split(b"\n")
    lines[7] = b"7,Austin,Texas,N/A,2026-01-11"
    [w] = load(engine, b"\n".join(lines)).warnings
    assert "amount was a number column and now comes as text (1 of the 200 values checked aren't numbers)" in w


def test_a_lost_heading_row(store, engine):
    load(engine, csv(), create=True)
    [w] = load(engine, csv().split(b"\n", 1)[1]).warnings
    assert "Almost every column name in orders__data changed" in w and "heading row may be missing" in w


def test_a_natural_key_that_left_holds_the_load(store, engine):
    load(engine, csv(), create=True)
    keys.choose_key(store, T, ["id"])
    load(engine, csv())
    r = load(engine, csv(head="order_no,city,state,amount,ordered"))
    assert r.status == "held" and r.rows == 0 and "nothing was loaded and the table was left as it was" in r.note
    assert "id looks like it was renamed to order_no" in r.note and "clear the natural key" in r.note
    assert values(store, f"SELECT COUNT(*) FROM {T}") == [(200,)]
    # put right, it carries on, and the next replay of the stored files leaves the held one out
    r = load(engine, csv())
    assert r.status == "succeeded" and r.warnings == [] and store.table_warnings() == {}


@pytest.fixture
def erp(tmp_path, store, engine):
    """A database source that loads incrementally."""
    path = tmp_path / "erp.db"
    db = sa.create_engine(f"sqlite:///{path}")
    with db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE orders (id INTEGER, city TEXT, changed TEXT)")
        for i in range(40):
            conn.exec_driver_sql("INSERT INTO orders VALUES (?, ?, ?)", (i, CITIES[i % 5], f"2026-01-01 00:00:{i:02d}"))
    out = engine.load_db_objects(f"sqlite:///{path}", [{"schema": "main", "name": "orders", "kind": "table", "source": "erp"}])
    assert out[0]["status"] == "succeeded", out
    table = store.search_runs(limit=1)[0].target_table
    keys.choose_increment(store, table, "changed")
    yield db, table
    db.dispose()


def test_an_incremental_column_that_left_loads_in_full_instead(store, engine, erp):
    db, table = erp
    with db.begin() as conn:
        conn.exec_driver_sql("INSERT INTO orders VALUES (99, 'Austin', '2026-02-01 00:00:00')")
    [r] = engine.reload_source("erp", incremental=True)
    assert (r.status, r.mode, r.rows, r.warnings) == ("succeeded", "incremental", 1, [])
    with db.begin() as conn:
        conn.exec_driver_sql("ALTER TABLE orders RENAME COLUMN changed TO modified")
    for _ in range(2):  # and every time after, until another is chosen
        [r] = engine.reload_source("erp", incremental="auto")
        assert (r.status, r.mode, r.rows) == ("succeeded", "replace", 41), r.error
        assert "ncremental" in r.note and "Preview Data" in r.note and "in full" in r.note
    assert values(store, f"SELECT COUNT(*) FROM {table}") == [(41,)]
    keys.choose_increment(store, table, "modified")
    [r] = engine.reload_source("erp", incremental="auto")
    assert (r.status, r.mode, r.warnings) == ("succeeded", "incremental", [])


def test_a_column_left_empty_by_an_incremental_load_keeps_its_type(tmp_path, store, engine):
    db = sa.create_engine(f"sqlite:///{tmp_path / 'visits.db'}")

    def add(start, amounts):
        with db.begin() as conn:
            for i, amount in enumerate(amounts, start):
                conn.exec_driver_sql("INSERT INTO visits VALUES (?, ?, ?)", (i, CITIES[i % 5], amount))

    def bring(start, amounts):
        add(start, amounts)
        [r] = engine.reload_source("clinic", incremental=True)
        assert r.status == "succeeded" and r.rows >= len(amounts), r
        return r.warnings

    with db.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE visits (id INTEGER, city TEXT, copay)")
    add(0, [None if i % 2 else i + 0.5 for i in range(100)])  # a column that's often empty
    engine.load_db_objects(str(db.url), [{"schema": "main", "name": "visits", "kind": "table", "source": "clinic"}])
    table = store.search_runs(limit=1)[0].target_table
    keys.choose_key(store, table, ["id"])
    engine.reload_source("clinic")
    keys.choose_increment(store, table, "id")
    some = [i + 0.5 for i in range(29)]
    for start in (1000, 2000):  # rows that have none yet, then rows that do (each load brings the last row again)
        assert bring(start, [None] * 30) == []
        assert bring(start + 500, [*some, None]) == []
    assert bring(3000, [None] * 30) == []
    [changed] = bring(4000, [*some, "n/a"])  # a real change is still said
    assert "copay was a number column and now comes as text" in changed
    db.dispose()


def test_a_source_that_cant_be_reached_is_still_an_error(store, engine, erp):
    db, table = erp
    with db.begin() as conn:
        conn.exec_driver_sql("DROP TABLE orders")
    [r] = engine.reload_source("erp", incremental=True)
    assert r.status == "failed" and "orders" in r.error


# -- loads that look wrong ----------------------------------------------------------------


def test_columns_shifted_in_excel(store, engine):
    """The headings stayed and the values moved: loaded, with a warning, every time until it's put right."""
    load(engine, csv(), create=True)
    for _ in range(2):
        r = load(engine, csv(seed=2, order=(0, 2, 1, 4, 3)))
        [w] = r.warnings
        assert r.status == "succeeded" and r.rows == 200
        assert "city now holds what was in state" in w and "state now holds what was in city" in w
        assert "The columns may have been moved around in the file" in w and "load it again" in w
        assert w.count(".") <= 8 and len(w) < 600  # a couple of sentences
    assert load(engine, csv(seed=3)).warnings == [] and store.table_warnings() == {}


def test_far_fewer_rows_or_none(store, engine):
    load(engine, csv(1000), create=True)
    assert "It brought 40 rows, where 1,000 is usual." in load(engine, csv(40)).warnings[0]
    assert "It brought 40 rows, where 1,000 is usual." in load(engine, csv(40)).warnings[0]  # not normal by itself
    engine.expect(T)  # until someone says it is
    assert load(engine, csv(45)).warnings == []
    assert "It brought 900 rows, where 45 is usual." in load(engine, csv(900)).warnings[0]


def test_values_unlike_before(store, engine):
    load(engine, csv(), create=True)
    [w] = load(engine, csv(seed=2, scale=5000)).warnings
    assert "amount is usually around" in w and "columns may have been moved" not in w
    lines = [l.split(b",") for l in csv(seed=2).split(b"\n")]
    [w] = load(engine, b"\n".join(b",".join(l[:3] + ([l[3]] if i == 0 else [b""]) + l[4:]) for i, l in enumerate(lines))).warnings
    assert "amount is empty" in w


def test_a_tiny_load_isnt_judged(store, engine):
    load(engine, csv(), create=True)
    assert load(engine, b"id,city\n901,Austin\n", mode="append").warnings == []
    assert load(engine, csv(5, order=(0, 2, 1, 4, 3), start=950), mode="append").warnings == []


def test_a_check_that_breaks_doesnt_break_the_load(store, engine, monkeypatch):
    load(engine, csv(), create=True)
    monkeypatch.setattr(drift, "compare_values", lambda *a, **k: 1 / 0)
    assert load(engine, csv(10)).status == "succeeded"


def test_what_is_remembered_holds_none_of_the_data(store, engine):
    load(engine, csv(), create=True)
    kept = str(store.get_shape(T))
    assert "Austin" not in kept and "Texas" not in kept


def current(store):
    return values(store, f'SELECT COUNT(*), SUM("ET_isCurrent"), SUM("ET_TOMBSTONE") FROM {T}')[0]


def test_a_load_cut_short_doesnt_mark_everything_deleted(store, engine):
    load(engine, csv(), create=True)
    keys.choose_key(store, T, ["id"])
    load(engine, csv())
    r = load(engine, csv(198))  # two rows really went
    assert "2 deleted in the source" in r.note and r.warnings == [] and current(store) == (200, 198, 2)
    [w] = load(engine, csv(40)).warnings
    assert "The rows that didn't come were not marked as deleted." in w and "then marks the missing rows as deleted" in w
    assert current(store) == (200, 198, 2)
    r = load(engine, b"id,city,state,amount,ordered\n")
    assert r.status == "held" and "no rows at all" in r.note and current(store) == (200, 198, 2)
    load(engine, csv(40))
    engine.expect(T)  # it's right: the next full load believes it
    r = load(engine, csv(40))
    assert "158 deleted in the source" in r.note and r.warnings == [] and current(store) == (200, 40, 160)


def test_an_incremental_load_with_nothing_new_into_a_history_table(store, engine, erp):
    _, table = erp
    keys.choose_key(store, table, ["id"])
    engine.reload_source("erp")
    keys.choose_increment(store, table, "id")
    store.save_table_key(table, ["city", "id"])
    db = erp[0]
    with db.begin() as conn:
        conn.exec_driver_sql("DELETE FROM orders WHERE id = 39")  # even the row at the boundary is gone
    [r] = engine.reload_source("erp", incremental=True)
    assert (r.status, r.rows, r.warnings) == ("succeeded", 0, []), r


# -- who's told -----------------------------------------------------------------------------


class Mailer:
    sent: list = []

    def send(self, to, subject, text, html_body=None):
        self.sent = [*self.sent, (subject, text, html_body)]


def test_a_groups_email_says_what_to_look_at(store, engine):
    load(engine, csv(), create=True)
    runner = GroupRunner(engine)
    runner.mailer = Mailer()
    gid = runner.create("Nightly", ["orders"], None, notify_to="a@x.com").id
    results = [{"source": "orders", "status": "succeeded", "rows": 5, "tables": 1, "warnings": ["<b>city</b> moved."]},
               {"source": "parts", "status": "held", "rows": 0, "tables": 0, "warnings": ["id is gone."]}]
    run_id = store.start_group_run(gid, "schedule")
    store.update_group_run(run_id, results, "succeeded")
    runner.email_result(gid, run_id)
    [(subject, text, html_body)] = runner.mailer.sent
    assert subject == "eyetable: Nightly succeeded, with something to look at"
    assert "Worth a look:\n  orders: <b>city</b> moved.\n  parts: id is gone." in text and "1 not loaded" in text
    assert "&lt;b&gt;city" in html_body and "<b>city" not in html_body


def test_a_group_run_with_a_held_table_isnt_a_failure(store, engine):
    load(engine, csv(), create=True)
    keys.choose_key(store, T, ["id"])
    runner = GroupRunner(engine)
    engine.ingest_upload("orders", "orders.csv", csv(), mode="replace")
    engine.reload_source = lambda *a, **k: [load(engine, csv(head="n,city,state,amount,ordered"))]
    out = runner._load("orders", None, None)
    assert out["status"] == "held" and out["error"] is None and "natural key" in out["warnings"][0]


def test_the_page_shows_it_until_someone_has_seen_it(store, engine):
    c = TestClient(create_app(engine, TOKEN))
    load(engine, csv(), create=True)
    load(engine, csv(20))
    [src] = c.get("/api/sources", headers=AUTH).json()
    assert "It brought 20 rows, where 200 is usual." in src["warnings"][0]["text"] and src["warnings"][0]["todo"]
    runs = c.get("/api/runs?status=warned", headers=AUTH)
    assert [len(r["warnings"]) for r in runs.json()["runs"]] == [1]
    assert c.post(f"/api/tables/{T}/expected", headers=AUTH).status_code == 200
    assert c.get("/api/sources", headers=AUTH).json()[0]["warnings"] == []
    assert c.post("/api/tables/nope/expected", headers=AUTH).status_code == 404


def test_a_table_takes_its_shape_along(store, engine):
    load(engine, csv(), create=True)
    store.move_table_settings(T, "renamed__data")
    assert store.get_shape("renamed__data") and not store.get_shape(T)
