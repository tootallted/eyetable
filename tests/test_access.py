"""Who sees which data (access.py): by tag, on every API route and in the query window."""

import os

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from eyetable import access, cli
from eyetable.access import Access, Scope
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.query import QueryError, QueryRunner
from eyetable.signin import Person, SignIn
from eyetable.store import CoreStore
from eyetable.users import Directory, UsersError

TOKEN = "test-token-0123456789"


# -- the rules -----------------------------------------------------------------------


@pytest.mark.parametrize("given,sees,hidden", [
    ({"all": True}, [["toys"], ["finance"], []], []),
    ({"all": True, "except": ["finance"]}, [["toys"], ["sales", "toys"]], [["finance"], ["toys", "finance"], []]),
    ({"all": True, "except": ["finance", "sales"]}, [["toys"]], [["finance"], ["sales"], ["sales", "toys"], []]),
    ({"tags": ["finance", "sales"]}, [["finance"], ["sales", "toys"]], [["toys"], []]),
    ({}, [], [["toys"], ["finance"], []]),
])
def test_what_each_choice_sees(given, sees, hidden):
    a = access.clean(given, {"toys", "finance", "sales"})
    assert access.load(a.as_dict()) == a
    assert all(a.sees(t) for t in sees) and not any(a.sees(t) for t in hidden)


def test_a_choice_that_makes_no_sense_is_refused():
    for bad in ({"all": True, "except": ["finnace"]}, {"tags": ["finance"], "except": ["toys"]}, {"tags": ["all"]},
                {"all": True, "tags": ["finance"]}, {"except": ["finance"]}, {"tags": ["not a tag"]}):
        with pytest.raises(access.AccessError):
            access.clean(bad, {"toys", "finance"})
    for unclear in (None, [], "all", {"all": "yes"}, {"all": 1}):
        assert access.load(unclear).nothing


def test_the_command_line_way_to_write_it():
    known = {"toys", "finance"}
    assert access.clean(access.parse("all"), known) == Access(all=True)
    assert access.clean(access.parse("#all, -#finance"), known) == Access(all=True, minus=frozenset({"finance"}))
    assert access.clean(access.parse("toys,finance"), known) == Access(tags=frozenset(known))
    assert access.clean(access.parse("nothing"), known).nothing


# -- users ---------------------------------------------------------------------------


def test_a_new_user_sees_nothing_until_someone_chooses(store):
    d = Directory(store)
    store.save_source("ledger", "file", {})
    store.set_source_tags("ledger", ["finance"])
    ann = d.save_user("ann@x.co", "reader")
    assert ann["sees"] == "nothing yet" and ann["sees_nothing"] and "password_hash" not in ann
    assert d.save_user("ann@x.co", "reader", access={"all": True, "except": ["finance"]})["sees"] == "everything except #finance"
    assert d.save_user("ann@x.co", "operator")["sees"] == "everything except #finance"  # a new role leaves it as it was
    assert d.save_user("ann@x.co", "power")["sees"] == "everything" and not d.access_of("ann@x.co", "power").limited
    with pytest.raises(UsersError, match="#finnace"):
        d.save_user("ann@x.co", "reader", access={"all": True, "except": ["finnace"]})
    store.set_source_tags("ledger", [])  # nothing has the tag now; saving what they have still works
    d.save_user("ann@x.co", "reader", access={"all": True, "except": ["finance"]})


def test_users_from_before_keep_seeing_everything(tmp_path):
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    s = CoreStore(url)
    s.init()
    s.save_user("old@x.co", "reader", None)
    with s.db.begin() as conn:
        conn.execute(sa.text("ALTER TABLE users DROP COLUMN access"))
    s = CoreStore(url)
    s.init()
    s.save_user("new@x.co", "reader", None)
    s.init()  # only the first time
    d = Directory(s)
    assert not d.access_of("old@x.co", "reader").limited and d.access_of("new@x.co", "reader").nothing


def test_choosing_from_the_command_line(store, monkeypatch):
    monkeypatch.setattr(cli, "_directory", lambda tenant=None: Directory(store))
    store.save_source("ledger", "file", {})
    store.set_source_tags("ledger", ["finance"])
    r = CliRunner().invoke(cli.app, ["users", "add", "ann@x.co", "--role", "developer", "--see", "all,-finance"])
    assert r.exit_code == 0 and "Developer, sees everything except #finance" in " ".join(r.output.split())


# -- the API -------------------------------------------------------------------------


@pytest.fixture
def world(store):
    engine = Engine(store)
    for name, tags in (("parts", ["toys"]), ("ledger", ["finance"]), ("mixed", ["toys", "finance"]), ("loose", [])):
        engine.ingest_upload(name, f"{name}.csv", f"id,what\n1,{name}-secret\n".encode(), create=True)
        store.set_source_tags(name, tags)
    signin = SignIn(TOKEN, allowed=None)
    app = create_app(engine, TOKEN, signin=signin)
    c = TestClient(app)
    d = signin.directory

    def as_(role, **given):
        email = f"{role}{abs(hash(str(given)))}@x.co"
        d.save_user(email, role, access=given)
        return {"Authorization": f"Bearer {signin.session_for(Person(email, 'google', None))['session']}"}

    return c, as_, store, app


ADMIN = {"Authorization": f"Bearer {TOKEN}"}


@pytest.mark.parametrize("given,seen", [
    ({"all": True}, {"parts", "ledger", "mixed", "loose"}),
    ({"all": True, "except": ["finance"]}, {"parts"}),
    ({"tags": ["finance"]}, {"ledger", "mixed"}),
    ({}, set()),
])
def test_every_list_leaves_out_what_they_dont_see(world, given, seen):
    c, as_, store, _ = world
    for name in ("parts", "ledger", "mixed", "loose"):
        assert c.post("/api/models", headers=ADMIN, json={"name": f"m_{name}", "sql": f"SELECT * FROM {name}"}).status_code == 200
        assert c.post("/api/groups", headers=ADMIN, json={"name": f"g_{name}", "members": [name]}).status_code == 200
        c.post(f"/api/sources/{name}/reload", headers=ADMIN, json={})
    h = as_("reader", **given)
    names = {"parts", "ledger", "mixed", "loose"}
    assert {s["name"] for s in c.get("/api/sources", headers=h).json()} == seen
    schema = c.get("/api/schema", headers=h).json()
    assert {s["name"] for s in schema["sources"]} == seen
    assert {n for n in names if any(t["table"].startswith(n + "__") for t in schema["tables"])} == seen
    assert {m["name"][2:] for m in c.get("/api/models", headers=h).json()} == seen
    assert {g["name"][2:] for g in c.get("/api/groups", headers=h).json()} == seen
    assert {r["source"] for r in c.get("/api/runs", headers=h).json()["runs"]} == seen
    assert {s for t in c.get("/api/tags", headers=h).json() for s in t["sources"]} == seen - {"loose"}
    assert {s for d in c.get("/api/destinations", headers=h).json() for s in d["sources"]} == seen
    for name in names:
        ok = name in seen
        assert (c.get(f"/api/sources/{name}/preview", headers=h).status_code == 200) == ok
        assert (c.get(f"/api/tables/{name}__data/keys", headers=h).status_code == 200) == ok
        assert (c.get(f"/api/models/m_{name}", headers=h).status_code == 200) == ok
        for sql in (f"SELECT * FROM {name}", f"SELECT what FROM {name}__data", f"SELECT * FROM {name}__data_current",
                    f"SELECT (SELECT max(what) FROM {name}__data) AS x", f"WITH a AS (SELECT * FROM {name}__data) SELECT * FROM a"):
            r = c.post("/api/query", headers=h, json={"sql": sql})
            assert (r.status_code == 200) == ok and (f"{name}-secret" in r.text) == ok, (sql, r.text)
    me = c.get("/api/session", headers=h).json()
    assert me["limited"] == (given != {"all": True}) and me["sees_nothing"] == (given == {})


def test_the_routes_are_all_accounted_for(world):
    """A new API call is refused to limited people until it's listed; this is where to decide."""
    _, _, _, app = world
    refused = {
        "/api/sources/{name}/tags", "/api/sources/{name}/naming", "/api/sources/{name}/destination", "/api/sources/{name}/jump",
        "/api/sources/{name}/objects", "/api/sources/{name}/tables", "/api/gsheets", "/api/gsheets/inspect", "/api/files/match",
        "/api/curl", "/api/curl/inspect", "/api/db/inspect", "/api/db/load", "/api/entra/sign-in", "/api/entra/sign-in/{flow_id}",
        "/api/objects/deploy", "/api/objects/{name}/call", "/api/google/connect", "/api/models/{name}/api",
        "/api/destinations/test", "/api/destinations/{dest_id}", "/api/jumps/{name}", "/api/jumps/{name}/test",
        "/api/jumps/{name}/trust", "/api/jumps/{name}/new-key", "/api/tables/{table}/key", "/api/audit",
        "/api/models/{name}/fast", "/api/models/{name}/limits", "/api/models/{name}/limits/{email}",
        "/api/saved-secrets", "/api/saved-secrets/{name}", "/api/billing", "/api/billing/cancel", "/api/billing/keep",
        "/api/promotion", "/api/promotion/places", "/api/promotion/places/{name}"}
    also = {("PUT", "/api/sources/{name}/settings"), ("POST", "/api/objects"), ("DELETE", "/api/objects/{name}"),
            ("POST", "/api/destinations"), ("POST", "/api/jumps"), ("DELETE", "/api/google")}
    no_sign_in = {"/api/health", "/api/signin", "/api/password/forgot", "/api/password/reset", "/api/hook", "/api/docs", "/api/openapi.json"}
    routes = {(m, r.path) for r in app.routes if getattr(r, "path", "").startswith("/api/") for m in r.methods if m != "HEAD"}
    assert set(access.LIMITED_ROUTES) <= routes  # each listed one exists
    undecided = {(m, p) for m, p in routes - set(access.LIMITED_ROUTES) - also
                 if p not in refused | no_sign_in and not p.startswith("/api/admin") and (m, p) != ("POST", "/api/session")}
    assert not undecided


def test_a_limited_developer_works_on_what_they_see_and_nothing_else(world):
    c, as_, store, _ = world
    h = as_("operator", tags=["toys"])  # sees parts and mixed
    assert c.post("/api/sources/parts/reload", headers=h, json={}).status_code == 200
    assert c.put("/api/tables/parts__data/key", headers=h, json={"columns": ["id"]}).status_code == 200
    for method, path, body in (
        ("POST", "/api/sources/ledger/reload", {}), ("POST", "/api/sources/ledger/sample", {}), ("GET", "/api/sources/ledger", None),
        ("GET", "/api/sources/ledger/settings", None), ("PUT", "/api/tables/ledger__data/key", {"columns": ["id"]}),
        ("PUT", "/api/tables/ledger__data/hidden", {"hidden": True}), ("POST", "/api/queue", {"source": "ledger"}),
        ("POST", "/api/tags/finance/run", {}), ("GET", "/api/sources/LEDGER", None), ("GET", "/api/sources/nowhere", None),
    ):
        assert c.request(method, path, headers=h, json=body).status_code == 404, (method, path)
    for method, path, body in (
        ("PUT", "/api/sources/parts/tags", {"tags": ["finance"]}),  # would give themselves, or others, more
        ("PUT", "/api/sources/parts/naming", {"name": "ledger"}), ("PUT", "/api/sources/parts/settings", {"folder": "/x"}),
        ("POST", "/api/curl", {"curl": "curl https://x.test", "name": "ledger"}), ("POST", "/api/objects", {"name": "v", "sql": "SELECT 1"}),
        ("POST", "/api/groups", {"name": "g", "members": ["parts", "ledger"]}),
        ("POST", "/api/groups", {"name": "g", "members": ["#finance"]}),
        ("GET", "/api/schema?destination=warehouse", None), ("POST", "/api/query", {"sql": "SELECT 1", "destination": "warehouse"}),
    ):
        assert c.request(method, path, headers=h, json=body).status_code == 403, (method, path)
    up = lambda name, **data: c.post(f"/api/sources/{name}/uploads", headers=h, data=data,  # noqa: E731
                                     files={"file": ("x.csv", b"id\n1\n")}).status_code
    assert up("parts") == 200 and up("ledger") == 403 and up("brand_new", create="true") == 403
    # models: only over what they see, wherever a table is named
    assert c.post("/api/models", headers=h, json={"name": "ok", "sql": "SELECT * FROM parts"}).status_code == 200
    sneaky = "SELECT p.id, (SELECT max(what) FROM ledger__data) AS x FROM parts p"
    assert c.post("/api/models", headers=h, json={"name": "no", "sql": sneaky}).status_code == 404
    c.post("/api/models", headers=ADMIN, json={"name": "theirs", "sql": "SELECT * FROM ledger"})
    r = c.post("/api/models", headers=h, json={"name": "theirs", "sql": "SELECT * FROM parts", "replace": True})
    assert r.status_code == 409 and "ledger" in store.get_model("theirs").sql


def test_jobs_group_runs_and_the_queue(world):
    c, as_, store, _ = world
    h, other = as_("operator", tags=["toys"]), as_("operator", tags=["finance"])
    job = c.post("/api/tables/parts__data/keys/scan", headers=h).json()["job_id"]
    assert c.get(f"/api/jobs/{job}", headers=h).status_code == 200 and c.get(f"/api/jobs/{job}", headers=other).status_code == 404
    item = c.post("/api/queue", headers=ADMIN, json={"source": "ledger"}).json()["item"]["id"]
    assert c.get("/api/queue", headers=h).json()["items"] == [] and len(c.get("/api/queue", headers=other).json()["items"]) == 1
    assert c.get(f"/api/queue/{item}/log", headers=h).status_code == 404 and c.get(f"/api/queue/{item}/log", headers=other).status_code == 200
    run = store.start_tag_run("finance")
    assert c.get(f"/api/group-runs/{run}", headers=h).status_code == 404
    toys = store.start_tag_run("toys")
    assert c.get(f"/api/group-runs/{toys}", headers=h).status_code == 200  # it has only just started
    store.update_group_run(toys, [{"source": "ledger", "status": "succeeded"}])  # it loaded what's hidden from them
    assert c.get(f"/api/group-runs/{toys}", headers=h).status_code == 404
    group = c.post("/api/groups", headers=h, json={"name": "g", "members": ["parts"]}).json()["id"]
    assert c.get(f"/api/group-runs/{store.start_group_run(group, 'manual')}", headers=h).status_code == 200
    assert c.get(f"/api/groups/{group}/runs", headers=other).status_code == 404


def test_a_change_applies_at_once_and_all_is_reserved(world):
    c, as_, store, _ = world
    h = as_("reader", tags=["toys"])
    assert c.get("/api/sources/parts", headers=h).status_code == 200
    store.set_source_tags("parts", ["finance"])
    assert c.get("/api/sources/parts", headers=h).status_code == 404
    assert c.put("/api/sources/parts/tags", headers=ADMIN, json={"tags": ["all"]}).status_code == 400


def test_the_admin_page_gets_what_it_needs(world):
    c, _, _, _ = world
    d = c.get("/api/admin/users", headers=ADMIN).json()
    assert sorted(d["table_tags"]) == [[], ["finance"], ["finance", "toys"], ["toys"]] and d["untagged"] == ["loose"]
    r = c.put("/api/admin/users/m@x.co", headers=ADMIN, json={"role": "reader", "access": {"all": True, "except": ["finance"]}})
    assert r.json()["sees"] == "everything except #finance" and r.json()["access"]["except"] == ["finance"]
    assert c.put("/api/admin/users/m@x.co", headers=ADMIN, json={"role": "reader", "access": {"tags": ["nope"]}}).status_code == 400


def test_one_table_loaded_by_two_sources_or_sent_elsewhere(store):
    store.save_source("a", "file", {"target": "shared"})
    store.save_source("b", "file", {"target": "shared"})
    store.save_source("c", "file", {"target": "shared", "destination": "wh"})
    store.set_source_tags("a", ["toys"])
    store.set_source_tags("b", ["finance"])
    store.set_source_tags("c", ["toys"])
    s = Scope(store, Access(all=True, minus=frozenset({"finance"})))
    assert not s.table("shared", "eyetable") and s.table("shared", "wh") and not s.table("shared")
    assert s.sources == {"c"} and s.tables() == set()


# -- Postgres itself refusing (needs a server: EYETABLE_TEST_PG_URL, a superuser's) ----


PG = os.environ.get("EYETABLE_TEST_PG_URL")


@pytest.mark.skipif(not PG, reason="EYETABLE_TEST_PG_URL is not set")
def test_postgres_refuses_what_they_dont_see():
    import threading

    from eyetable.authoring import Author

    admin = sa.create_engine(PG, isolation_level="AUTOCOMMIT")
    url = sa.make_url(PG)
    with admin.connect() as conn:
        for sql in ("DROP DATABASE IF EXISTS et_access", "DROP ROLE IF EXISTS et_main, et_reader, et_limited, et_author",
                    *(f"CREATE ROLE {r} LOGIN PASSWORD 'x'" for r in ("et_main", "et_reader", "et_limited", "et_author")),
                    "CREATE DATABASE et_access OWNER et_main"):
            conn.execute(sa.text(sql))
    at = lambda user: url.set(username=user, password="x", database="et_access").render_as_string(hide_password=False)  # noqa: E731
    with sa.create_engine(url.set(database="et_access"), isolation_level="AUTOCOMMIT").connect() as conn:
        conn.execute(sa.text("CREATE SCHEMA eyetable_views AUTHORIZATION et_author"))
    store = CoreStore(at("et_main"), "eyetable", "eyetable_raw")
    store.init()
    q = QueryRunner(store, at("et_reader"), 5, at("et_limited"))
    engine = Engine(store)
    for name, tag in (("parts", "toys"), ("ledger", "finance"), ("loose", None)):
        engine.ingest_upload(name, "f.csv", f"id,what\n1,{name}-secret\n".encode(), create=True)
        store.set_source_tags(name, [tag] if tag else [])
    author = Author(store, at("et_author"), "eyetable_views", reader="et_reader")
    author.setup()
    assert not author.problem
    q.views_schema, q.limited.author = author.schema, author
    author.save("v_parts", "SELECT * FROM eyetable_raw.parts__data")
    author.save("v_ledger", "SELECT * FROM eyetable_raw.ledger__data")
    author.save("v_on_v", "SELECT * FROM eyetable_views.v_ledger")
    author.save("copied", "CREATE TABLE eyetable_views.copy_ledger AS SELECT * FROM eyetable_raw.ledger__data")
    author.call("copied")
    toys = Scope(store, Access(all=True, minus=frozenset({"finance"}))).tables()
    finance = Scope(store, Access(tags=frozenset({"finance"}))).tables()
    aliases = {"parts": "parts__data", "ledger": "ledger__data"}
    ask = lambda sql, only, **a: q.run(sql, 100, a or None, only).rows  # noqa: E731

    assert q.readable(toys) == {"parts__data", "parts__data_current", "eyetable_views.v_parts"}
    for sql in ("SELECT what FROM parts", "SELECT what FROM eyetable_raw.parts__data", "SELECT what FROM parts__data_current",
                "SELECT what FROM v_parts"):
        assert ask(sql, toys, parts="parts__data") == [["parts-secret"]], sql
    dynamic = "SELECT query_to_xml('select what from eyetable_raw.ledger__data', true, true, '')::text"
    hidden = ("SELECT what FROM eyetable_raw.ledger__data", "SELECT what FROM eyetable_raw.ledger__data_current",
              "SELECT what FROM eyetable_views.v_ledger", "SELECT what FROM eyetable_views.v_on_v",
              "SELECT what FROM eyetable_views.copy_ledger", "SELECT what FROM eyetable_raw.loose__data",
              "SELECT * FROM eyetable.sources", "SELECT * FROM eyetable.users", "SELECT * FROM eyetable.runs", dynamic,
              "SELECT * FROM (SELECT set_config('role', 'et_main', true)) a, eyetable_raw.ledger__data",
              "SELECT * FROM eyetable_views.as_of(NULL::eyetable_raw.ledger__data, now()::timestamp)",
              "TABLE eyetable_raw.ledger__data")
    for sql in hidden:
        with pytest.raises(QueryError, match="denied|not exist|permission"):
            ask(sql, toys)
    assert ask("SELECT count(*) FROM pg_stats WHERE tablename LIKE 'ledger%'", toys) == [[0]]
    # the next person has other access: theirs is given, the last one's taken away
    assert ask("SELECT what FROM eyetable_views.v_on_v", finance) == [["ledger-secret"]]
    with pytest.raises(QueryError, match="denied"):
        ask("SELECT what FROM eyetable_raw.parts__data", finance)
    with pytest.raises(QueryError, match="denied"):
        ask("SELECT what FROM eyetable_raw.ledger__data", set())
    engine.ingest_upload("ledger", "f.csv", b"id,what\n1,ledger-secret\n")  # a load swaps the table; still right after
    assert ask("SELECT what FROM ledger__data", finance) == [["ledger-secret"]]
    assert aliases  # everyone else's queries are as they were
    assert q.run("SELECT what FROM ledger__data", 10).rows == [["ledger-secret"]]

    # many at once, with different access: nobody ever sees the other's
    wrong, answers = [], []

    def go(only, mine, theirs):
        for _ in range(6):
            try:
                answers.append(ask(f"SELECT what FROM {mine}__data, pg_sleep(0.01)", only) == [[f"{mine}-secret"]])
            except QueryError as exc:
                wrong.append(str(exc))
            try:
                wrong.append(ask(f"SELECT what FROM {theirs}__data", only))
            except QueryError:
                pass

    threads = [threading.Thread(target=go, args=a) for a in [(toys, "parts", "ledger"), (finance, "ledger", "parts")] * 4]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not wrong and len(answers) == 48 and all(answers)

    # a role with rights of its own is never used
    with admin.connect() as conn:
        conn.execute(sa.text("GRANT et_main TO et_limited"))
    with pytest.raises(QueryError, match="rights of its own"):
        ask("SELECT 1", toys)
    with admin.connect() as conn:
        conn.execute(sa.text("REVOKE et_main FROM et_limited"))
    with store.db.begin() as conn:
        conn.execute(sa.text("GRANT SELECT ON eyetable_raw.ledger__data TO PUBLIC"))
    with pytest.raises(QueryError, match="more rights"):
        ask("SELECT 1", toys)
    with pytest.raises(QueryError, match="aren't set up"):
        QueryRunner(store, at("et_reader"), 5).run("SELECT 1", 1, None, toys)
