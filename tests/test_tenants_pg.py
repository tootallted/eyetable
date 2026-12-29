"""Tenants on a real Postgres server: making their databases, and one tenant's logins trying another's.

Needs EYETABLE_TEST_PG_URL, a superuser's. Everything it makes there is named for this test."""

import os

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from eyetable import cli, config, provision, serving, vault
from eyetable.config import Settings
from eyetable.control import Control, TenantPeople
from eyetable.credentials import OWN_SETTINGS
from eyetable.signin import Person, SignIn
from eyetable.store import CoreStore
from eyetable.users import Directory
from test_tenants import upgraded

PG = os.environ.get("EYETABLE_TEST_PG_URL")
pytestmark = pytest.mark.skipif(not PG, reason="EYETABLE_TEST_PG_URL is not set")
TOKEN, KEY, NEW_KEY = "test-token-0123456789", Fernet.generate_key().decode(), Fernet.generate_key().decode()


def shows(url, *parts):
    return sa.make_url(url).set(**dict(parts)).render_as_string(hide_password=False)


def run(url, sql):
    engine = sa.create_engine(url, isolation_level="AUTOCOMMIT", poolclass=sa.NullPool)
    with engine.connect() as conn:
        result = conn.exec_driver_sql(sql)
        return result.all() if result.returns_rows else []


def clear():
    for (name,) in run(PG, "SELECT datname FROM pg_database WHERE datname ~ '^(eyetable_t[0-9]+|eyetable_control|et_home)$'"):
        run(PG, f"DROP DATABASE {name} WITH (FORCE)")
    for (name,) in run(PG, "SELECT rolname FROM pg_roles WHERE rolname ~ '^(eyetable_t[0-9]+.*|eyetable_control|et_home.*|et_provision)$' ORDER BY rolname = 'et_provision'"):
        run(PG, f"DROP ROLE {name}")


def test_from_one_organization_to_several(tmp_path, monkeypatch):
    clear()
    home, prov = shows(PG, ("username", "et_home"), ("password", "x"), ("database", "et_home")), shows(PG, ("username", "et_provision"), ("password", "x"))
    for sql in ("CREATE ROLE et_home LOGIN PASSWORD 'x'", "CREATE DATABASE et_home OWNER et_home", "CREATE ROLE et_home_query LOGIN PASSWORD 'x'",
                "CREATE ROLE et_provision LOGIN CREATEDB CREATEROLE PASSWORD 'x'"):  # no superuser
        run(PG, sql)
    for name in OWN_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    env = tmp_path / ".env"
    env.write_text(f"EYETABLE_DATABASE_URL={home}\nEYETABLE_SECRET_KEY={KEY}\nEYETABLE_PROVISION_DATABASE_URL={prov}\n"
                   f"EYETABLE_QUERY_DATABASE_URL={shows(home, ('username', 'et_home_query'))}\n")
    from dotenv import load_dotenv

    monkeypatch.setattr(config, "load_dotenv", lambda: load_dotenv(env))  # and never a real .env
    monkeypatch.setattr(config, "find_dotenv", lambda: str(env))

    # today's eyetable: people and customers
    store = CoreStore(home, "eyetable", "eyetable_raw")
    store.init()
    d = Directory(store)
    red, blue = d.save_customer("Red Co")["id"], d.save_customer("Blue Co")["id"]
    d.save_user("ted@home.co", "admin")
    d.save_user("only@red.co", "power", [red])
    d.save_user("both@x.co", "operator", [red, blue])
    d.save_user("none@home.co", "reader", [])
    store.set_password("only@red.co", "a-hash", False)

    def eyetable(*args, **kw):
        # each command is a process of its own: it takes its settings from .env
        with pytest.MonkeyPatch.context() as mp:
            for name in OWN_SETTINGS:
                mp.delenv(name, raising=False)
            before = dict(os.environ)
            try:
                return CliRunner().invoke(cli.app, list(args), **kw)
            finally:
                os.environ.clear()
                os.environ.update(before)

    r = eyetable("tenants", "setup", "--name", "Home Co", input="n\n")
    assert r.exit_code == 1 and "moves to Red Co, Blue Co" in " ".join(r.output.split()) and "CONTROL" not in env.read_text(), r.output
    r = eyetable("tenants", "setup", "--name", "Home Co", input="y\n")
    assert r.exit_code == 0, r.output
    line = next(x for x in env.read_text().splitlines() if x.startswith("EYETABLE_CONTROL_DATABASE_URL="))
    control = Control(line.split("=", 1)[1], KEY)
    ids = {t["customer"]: t["id"] for t in control.list_tenants()}
    assert [t["label"] for t in control.list_tenants()] == ["Home Co", "Blue Co \u00b7 Prod", "Red Co \u00b7 Prod"]
    assert control.account("ted@home.co") == "admin" and control.roles_of("only@red.co") == {ids["Red Co"]: "power"}
    assert control.roles_of("both@x.co") == {ids["Red Co"]: "operator", ids["Blue Co"]: "operator"} and control.roles_of("none@home.co") == {ids["Home Co"]: "reader"}
    assert control.get_password("only@red.co")["password_hash"] == "a-hash"
    assert eyetable("tenants", "setup", "--name", "Home Co", "--yes").exit_code != 0  # once
    for name in ("red co", "Blue Co / Prod"):
        r = eyetable("tenants", "add", name)
        assert r.exit_code == 0, r.output
    assert eyetable("tenants", "add", "Red Co").exit_code != 0
    logins = {n: control.open_tenant(ids[n])[0] for n in ("Red Co", "Blue Co")}
    names = {n: sa.make_url(u["main"]).database for n, u in logins.items()}
    assert set(names.values()) == {f"eyetable_t{ids[n]}" for n in logins}  # no customer's name in Postgres

    # no login of one may connect to another's database, the home one, or the directory
    everywhere = [*names.values(), "et_home", "eyetable_control"]
    for n, urls in logins.items():
        for what, url in urls.items():
            for db in everywhere:
                if db == names[n]:
                    assert run(shows(url, ("database", db)), "SELECT 1") == [(1,)]
                    continue
                with pytest.raises(sa.exc.OperationalError, match="permission denied|does not have CONNECT"):
                    run(shows(url, ("database", db)), "SELECT 1")
            with pytest.raises(sa.exc.DBAPIError, match="permission denied"):
                run(url, "COMMIT; BEGIN READ WRITE; CREATE ROLE sneak LOGIN")
    for db in names.values():
        with pytest.raises(sa.exc.OperationalError):  # nor the login that made it, or home's
            run(shows(home, ("database", db)), "SELECT 1")
        with pytest.raises(sa.exc.OperationalError):
            run(shows(prov, ("database", db)), "SELECT 1")

    # home's own logins still may, and can still make the temporary tables queries use
    run(shows(home, ("username", "et_home_query")), "CREATE TEMP TABLE x (a int)")

    # the server, with both running on their own databases
    monkeypatch.setenv("EYETABLE_SECRET_KEY", KEY)
    monkeypatch.setenv("EYETABLE_CONTROL_DATABASE_URL", line.split("=", 1)[1])
    monkeypatch.setenv("EYETABLE_PROVISION_DATABASE_URL", prov)
    said = []
    door = serving.server(Settings(home, "eyetable", "eyetable_raw"), TOKEN, lambda: SignIn(TOKEN), None, {}, said.append)
    door.tenants.sync()
    try:
        assert all(t["running"] for t in door.tenants.list()), said
        c, front = TestClient(door), SignIn(TOKEN)
        h = lambda who: {"Authorization": f"Bearer {front.session_for(Person(who, 'google'))['session']}"}  # noqa: E731
        for n, short in (("Red Co", "red"), ("Blue Co", "blue")):
            admin = {**h("ted@home.co"), "X-Eyetable-Tenant": str(ids[n])}
            for source in ("ledger", "hidden"):
                r = c.post(f"/api/sources/{source}/uploads", headers=admin, data={"create": "true"},
                           files={"file": ("l.csv", f"id,what\n1,{short}-{source}\n".encode())})
                assert r.status_code == 200, r.text
            c.put("/api/sources/ledger/tags", headers=admin, json={"tags": ["t"]})
            Directory(door.tenants.app(ids[n]).state.store, TenantPeople(control, ids[n])).save_user(f"some@{short}.co", "reader", access={"tags": ["t"]})
        ask = lambda who, sql: c.post("/api/query", headers=h(who), json={"sql": sql})  # noqa: E731
        assert "red-ledger" in ask("only@red.co", "SELECT * FROM ledger").text
        assert "red-ledger" in ask("some@red.co", "SELECT * FROM ledger").text  # limited to a tag, inside their tenant
        assert ask("some@red.co", "SELECT * FROM hidden").status_code >= 400
        other = names["Blue Co"]
        for sql in (f"SELECT * FROM {other}.eyetable_raw.ledger", "SELECT * FROM eyetable.sources", "SELECT rolpassword FROM pg_authid",
                    f"SELECT * FROM dblink('dbname={other}', 'select 1') AS t(a int)", "SELECT pg_read_file('/etc/passwd')",
                    "SELECT * FROM pg_stat_file('PG_VERSION')"):
            r = ask("only@red.co", sql)
            assert r.status_code >= 400 and "blue-" not in r.text, (sql, r.text)
        # what else is running on the server is there to see in Postgres, but not what it says
        c.post("/api/query", headers=h("some@blue.co"), json={"sql": "SELECT 'blue-query' FROM ledger"})
        assert "blue-" not in ask("only@red.co", "SELECT datname, usename, query FROM pg_stat_activity").text
        assert "Blue" not in ask("only@red.co", "SELECT * FROM pg_database").text

        # added on the page
        r = c.post("/api/admin/tenants", headers=h("ted@home.co"), json={"name": "Dev", "customer": "Red Co"})
        assert r.status_code == 200 and r.json()["running"] and r.json()["label"] == "Red Co \u00b7 Dev", r.text
        assert c.get("/api/sources", headers={**h("only@red.co"), "X-Eyetable-Tenant": str(r.json()["id"])}).status_code == 403  # not given it
        green = {**h("ted@home.co"), "X-Eyetable-Tenant": str(r.json()["id"])}
        assert c.get("/api/sources", headers=green).json() == []
        # a view saved from the query window lands in the tenant's own database
        r = c.post("/api/objects/deploy", headers=h("only@red.co"), json={"sql": "CREATE VIEW mine AS SELECT what FROM ledger__data"})
        assert r.status_code == 200, r.text
        assert "red-ledger" in ask("only@red.co", "SELECT * FROM mine").text and ask("some@blue.co", "SELECT * FROM mine").status_code >= 400
    finally:
        door.tenants.stop()

    # replacing the server's key covers the directory: the tenants' logins still open, with only the new key
    assert vault.rotate(control, f"{NEW_KEY},{KEY}", force=True) >= 10
    assert Control(line.split("=", 1)[1], NEW_KEY).open_tenant(ids["Red Co"])[0] == logins["Red Co"]


def test_a_directory_from_before_customers_had_tenants():
    clear()
    run(PG, "CREATE DATABASE eyetable_control")
    control = upgraded(shows(PG, ("database", "eyetable_control")))
    control.add_tenant("Dev", customer="Another")  # two customers may both have a Dev
    control.db.dispose()
    clear()


def test_a_failure_leaves_nothing_behind():
    clear()
    run(PG, "CREATE ROLE et_provision LOGIN CREATEDB CREATEROLE PASSWORD 'x'")
    prov = shows(PG, ("username", "et_provision"), ("password", "x"))
    run(PG, "CREATE ROLE eyetable_t7_author")  # in the way
    with pytest.raises(provision.ProvisionError, match="eyetable_t7_author"):
        provision.create_tenant(prov, 7)
    assert run(PG, "SELECT rolname FROM pg_roles WHERE rolname ~ '^eyetable_t7'") == [("eyetable_t7_author",)]
    run(PG, "DROP ROLE eyetable_t7_author")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(provision, "VIEWS_SCHEMA", "not a name")  # fails at the last step but one
        with pytest.raises(provision.ProvisionError):
            provision.create_tenant(prov, 7)
    assert run(PG, "SELECT rolname FROM pg_roles WHERE rolname ~ '^eyetable_t7'") == []
    assert run(PG, "SELECT datname FROM pg_database WHERE datname = 'eyetable_t7'") == []
    clear()


def test_promoting_between_real_databases(monkeypatch):
    """Views, database sources and types as Postgres has them: from one tenant's database to another's."""
    clear()
    for name in OWN_SETTINGS:
        monkeypatch.delenv(name, raising=False)
    home, prov = shows(PG, ("username", "et_home"), ("password", "x"), ("database", "et_home")), shows(PG, ("username", "et_provision"), ("password", "x"))
    for sql in ("CREATE ROLE et_home LOGIN PASSWORD 'x'", "CREATE DATABASE et_home OWNER et_home", "CREATE ROLE et_provision LOGIN CREATEDB CREATEROLE PASSWORD 'x'"):
        run(PG, sql)
    # two stages' own databases, one a column behind
    run(home, "CREATE SCHEMA dev_erp"), run(home, "CREATE SCHEMA test_erp")
    run(home, "CREATE TABLE dev_erp.orders (id int PRIMARY KEY, what text, price numeric(10,2))"), run(home, "INSERT INTO dev_erp.orders VALUES (1, 'dev', 1.5)")
    run(home, "CREATE TABLE test_erp.orders (id int PRIMARY KEY, what text)"), run(home, "INSERT INTO test_erp.orders VALUES (1, 'test')")
    url = provision.create_control(prov)
    monkeypatch.setenv("EYETABLE_SECRET_KEY", KEY), monkeypatch.setenv("EYETABLE_CONTROL_DATABASE_URL", url), monkeypatch.setenv("EYETABLE_PROVISION_DATABASE_URL", prov)
    control = Control(url, KEY)
    control.init()
    control.add_tenant("Home Co", home=True)
    door = serving.server(Settings(home, "eyetable", "eyetable_raw"), TOKEN, lambda: SignIn(TOKEN), None, {"requests_per_minute": 100_000}, lambda text: None)
    try:
        dev, test = (door.tenants.add(n, "Acme")["id"] for n in ("Dev", "Test"))
        address = f"{sa.make_url(PG).host}:{sa.make_url(PG).port or 5432}"
        for t in (dev, test):
            door.tenants.change(t, None, None, [address])
        door.tenants.sync()
        c = TestClient(door)
        h = lambda t: {"Authorization": f"Bearer {TOKEN}", "X-Eyetable-Tenant": str(t)}  # noqa: E731

        def ok(method, path, t, **body):
            r = c.request(method, path, headers=h(t), **({"json": body} if body else {}))
            assert r.status_code < 300, (path, r.text)
            return r.json()

        ok("PUT", f"/api/admin/customers/{control.find_customer('Acme')['id']}/path", dev, tenants=[dev, test])
        engine = door.tenants.app(dev).state.engine
        engine.load_db_objects(home, [{"schema": "dev_erp", "name": "orders", "kind": "table", "source": "orders"}])
        ok("PUT", "/api/tables/orders__data/key", dev, columns=["id"])
        ok("POST", "/api/objects", dev, name="b_orders", sql="SELECT id, what, price FROM orders")
        ok("POST", "/api/objects", dev, name="a_orders", sql="SELECT count(*) AS n FROM eyetable_views.b_orders")  # by name, before the one it reads
        ok("POST", "/api/models", dev, name="orders", sql="SELECT * FROM eyetable_views.b_orders")

        p = ok("GET", "/api/promotion", dev)
        items = {i["id"]: i for i in p["items"]}
        assert not items["source:orders"]["ready"] and items["view:a_orders"]["needs"] == ["view:b_orders"] and items["model:orders"]["needs"] == ["view:b_orders"]
        assert items["view:b_orders"]["needs"] == ["source:orders"]
        bad = c.put("/api/promotion/places/orders", headers=h(dev), json={"tenant_id": test, "connection": home, "schema": "nowhere"})
        assert bad.status_code == 400 and "nothing was changed" in bad.text
        ok("PUT", "/api/promotion/places/orders", dev, tenant_id=test, connection=home, schema="test_erp")
        p = ok("GET", "/api/promotion", dev)
        r = ok("POST", "/api/promotion", dev, items=[i["id"] for i in p["items"]], seen=p["seen"], load=True)
        results = {x["id"]: x for x in r["results"]}
        assert {x["status"] for x in r["results"]} == {"done"}, r
        assert "no column price" in str(results["source:orders"]["issues"])  # that database is behind: said before the load is
        queue = door.tenants.app(test).state.load_queue
        assert queue.wait(queue.list()[0]["id"], 30)["status"] == "succeeded"
        rows = ok("POST", "/api/query", test, sql="SELECT * FROM eyetable_views.b_orders")["rows"]
        assert rows == [[1, "test", None]] or rows == [{"id": 1, "what": "test", "price": None}], rows
        assert ok("POST", "/api/query", test, sql="SELECT * FROM eyetable_views.a_orders")["rows"]
        again = {i["id"]: i for i in ok("GET", "/api/promotion", dev)["items"]}
        assert {i["state"] for i in again.values()} == {"same"}, [(i["id"], i["changes"]) for i in again.values()]
        before = run(control.open_tenant(test)[0]["main"], "SELECT * FROM eyetable_raw.orders__data")
        # a column that has to be wider, while a view uses it: the rest goes, and it's said
        run(home, "ALTER TABLE dev_erp.orders ALTER COLUMN id TYPE text"), run(home, "ALTER TABLE dev_erp.orders ADD COLUMN note text")
        run(control.open_tenant(dev)[0]["main"], "ALTER TABLE eyetable_raw.orders__data ADD COLUMN note text")
        run(control.open_tenant(test)[0]["main"], "ALTER TABLE eyetable_raw.orders__data ADD COLUMN mine text")
        p = ok("GET", "/api/promotion", dev)
        item = next(i for i in p["items"] if i["id"] == "source:orders")
        assert any("note (text)" in x for x in item["changes"]) and "mine in Test" in str(item["issues"])
        r = ok("POST", "/api/promotion", dev, items=["source:orders"], seen=p["seen"])
        after = run(control.open_tenant(test)[0]["main"], "SELECT * FROM eyetable_raw.orders__data")
        assert r["results"][0]["status"] == "done" and [a[:4] for a in after] == [b[:4] for b in before]
    finally:
        door.tenants.stop()
        for app in door.tenants.apps():
            app.state.store.db.dispose()
