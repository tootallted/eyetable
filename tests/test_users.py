"""Users, roles and customers (users.py), and the API enforcing the roles."""

import pytest
from fastapi.testclient import TestClient

from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.signin import Person, SignIn
from eyetable.users import Directory, UsersError, allowed_for

TOKEN = "test-token-0123456789"


@pytest.fixture
def directory(store):
    return Directory(store)


def test_users_roles_and_customers(directory):
    acme = directory.save_customer("Acme")
    globex = directory.save_customer("Globex")
    ada = directory.save_user("Ada@Example.com", "operator", [acme["id"]])
    assert (ada["email"], ada["role"], ada["customers"], ada["all_customers"]) == ("ada@example.com", "operator", [acme["id"]], False)
    boss = directory.save_user("boss@example.com", "admin")
    assert boss["all_customers"] and boss["customers"] == sorted([acme["id"], globex["id"]])  # every customer
    members = {c["name"]: c["members"] for c in directory.customers()}
    assert members == {"Acme": ["ada@example.com", "boss@example.com"], "Globex": ["boss@example.com"]}
    assert directory.role_of("ADA@example.com") == "operator" and directory.role_of("nobody@example.com") is None

    with pytest.raises(UsersError, match="isn't an email"):
        directory.save_user("ada", "reader")
    with pytest.raises(UsersError, match="role is one of"):
        directory.save_user("x@example.com", "owner")
    with pytest.raises(UsersError, match="no customer"):
        directory.save_user("x@example.com", "reader", [999])
    with pytest.raises(UsersError, match="only admin"):
        directory.save_user("boss@example.com", "reader")
    with pytest.raises(UsersError, match="only admin"):
        directory.remove_user("boss@example.com")
    with pytest.raises(UsersError, match="already a customer"):
        directory.save_customer("acme")

    assert directory.remove_customer(globex["id"])["name"] == "Globex"
    assert directory.user("ada@example.com")["customers"] == [acme["id"]]
    directory.remove_user("ada@example.com")
    assert directory.role_of("ada@example.com") is None


def test_what_each_role_may_do():
    assert allowed_for("reader", "GET", "/api/sources") is None
    assert allowed_for("reader", "POST", "/api/query") is None
    assert "reader" in allowed_for("reader", "POST", "/api/sources/x/reload")
    assert allowed_for("operator", "POST", "/api/sources/x/reload") is None
    assert "only admins" in allowed_for("operator", "GET", "/api/admin/users")
    assert allowed_for("admin", "DELETE", "/api/admin/users/x@example.com") is None


@pytest.fixture
def client(store):
    engine = Engine(store)
    engine.ingest_upload("parts", "p.csv", b"id\n1\n", create=True)
    signin = SignIn(TOKEN, allowed=None)
    app = create_app(engine, TOKEN, signin=signin)
    directory = signin.directory
    directory.save_user("boss@example.com", "admin")
    directory.save_user("op@example.com", "operator")
    directory.save_user("read@example.com", "reader")

    def as_(email):
        session = signin.session_for(Person(email, "google", None))["session"]
        return {"Authorization": f"Bearer {session}"}

    return TestClient(app), as_, directory


def test_the_api_enforces_the_roles(client):
    c, as_, directory = client
    reader, operator, admin = as_("read@example.com"), as_("op@example.com"), as_("boss@example.com")
    assert c.get("/api/sources", headers=reader).status_code == 200
    assert c.post("/api/query", headers=reader, json={"sql": "SELECT 1"}).status_code == 200
    r = c.post("/api/sources/parts/reload", headers=reader, json={})
    assert r.status_code == 403 and "reader" in r.json()["detail"]
    assert c.post("/api/sources/parts/reload", headers=operator, json={}).status_code == 200
    assert c.get("/api/admin/users", headers=operator).status_code == 403
    assert c.get("/api/admin/users", headers=admin).status_code == 200
    assert c.get("/api/admin/users", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200  # the token is an admin

    me = c.get("/api/session", headers=operator).json()
    assert (me["email"], me["role"], me["provider"]) == ("op@example.com", "operator", "google")
    directory.save_user("op@example.com", "reader")  # a change of role applies at once
    assert c.post("/api/sources/parts/reload", headers=operator, json={}).status_code == 403
    directory.remove_user("op@example.com")  # and a removed user's session stops working
    assert c.get("/api/sources", headers=operator).status_code == 401
    assert c.get("/api/sources", headers=as_("stranger@example.com")).status_code == 401


def test_the_admin_api(client):
    c, as_, _ = client
    admin = as_("boss@example.com")
    acme = c.post("/api/admin/customers", headers=admin, json={"name": "Acme"}).json()
    r = c.put("/api/admin/users/new@example.com", headers=admin, json={"role": "reader", "customers": [acme["id"]]})
    assert r.status_code == 200 and r.json()["customers"] == [acme["id"]]
    listed = c.get("/api/admin/users", headers=admin).json()
    assert {u["email"]: u["role"] for u in listed["users"]} == {
        "boss@example.com": "admin", "new@example.com": "reader", "op@example.com": "operator", "read@example.com": "reader"}
    assert listed["customers"][0]["members"] == ["boss@example.com", "new@example.com"]
    assert c.put(f"/api/admin/customers/{acme['id']}", headers=admin, json={"name": "Acme Corp"}).json()["name"] == "Acme Corp"
    assert c.delete("/api/admin/users/boss@example.com", headers=admin).status_code == 409  # the only admin
    assert c.delete(f"/api/admin/customers/{acme['id']}", headers=admin).status_code == 200
    assert c.put("/api/admin/users/x@example.com", headers=admin, json={"role": "boss"}).status_code == 400


def test_sign_in_is_on_once_there_are_users(store):
    signin = SignIn(TOKEN, allowed=None)
    create_app(Engine(store), TOKEN, signin=signin)
    assert signin.options()["enabled"] is False
    signin.directory.save_user("boss@example.com", "admin")
    assert signin.options()["enabled"] is True


def test_a_user_can_be_disabled_and_enabled_again(client):
    c, as_, directory = client
    admin, operator = as_("boss@example.com"), as_("op@example.com")
    assert c.get("/api/sources", headers=operator).status_code == 200
    r = c.put("/api/admin/users/op@example.com/disabled", headers=admin, json={"disabled": True})
    assert r.status_code == 200 and r.json()["disabled"] is True and r.json()["role"] == "operator"  # role kept
    assert c.get("/api/sources", headers=operator).status_code == 401  # their session stops at once
    assert directory.role_of("op@example.com") is None  # and sign-in finds no role for them: refused
    assert c.put("/api/admin/users/op@example.com/disabled", headers=admin, json={"disabled": False}).json()["disabled"] is False
    assert c.get("/api/sources", headers=operator).status_code == 200  # back, with the same session
    # the only admin can't be disabled, and no one can disable themselves
    assert c.put("/api/admin/users/boss@example.com/disabled", headers=admin, json={"disabled": True}).status_code == 409
    directory.save_user("boss2@example.com", "admin")
    r = c.put("/api/admin/users/boss@example.com/disabled", headers=admin, json={"disabled": True})
    assert r.status_code == 409 and "yourself" in r.json()["detail"]
    r = c.put("/api/admin/users/boss@example.com/disabled", headers={"Authorization": f"Bearer {TOKEN}"}, json={"disabled": True})
    assert r.status_code == 200  # another admin (here the token) can
    assert c.put("/api/admin/users/nobody@example.com/disabled", headers=as_("boss2@example.com"), json={"disabled": True}).status_code == 404


def test_older_users_tables_get_the_column(tmp_path):
    import sqlalchemy as sa
    from eyetable.store import CoreStore

    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    with sa.create_engine(url).begin() as conn:
        conn.execute(sa.text("CREATE TABLE users (email VARCHAR(254) PRIMARY KEY, role VARCHAR(16) NOT NULL, name TEXT, "
                             "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL, last_sign_in_at DATETIME, "
                             "last_provider VARCHAR(16))"))
        conn.execute(sa.text("INSERT INTO users VALUES ('a@example.com', 'admin', NULL, '2026-11-30', '2026-11-30', NULL, NULL)"))
    store = CoreStore(url)
    store.init()
    assert store.get_user_role("a@example.com") == "admin"  # an existing user stays enabled
    assert Directory(store).users()[0]["disabled"] is False
    assert Directory(store).users()[0]["password"] == "none"  # and gets the password columns, empty
    assert store.get_password("a@example.com")["password_hash"] is None
