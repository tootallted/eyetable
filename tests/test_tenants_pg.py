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
