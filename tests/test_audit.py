"""The change log (audit.py): who changed what."""

import re

import pytest
from fastapi.testclient import TestClient

from eyetable import audit
from eyetable.api import create_app
from eyetable.engine import Engine
from eyetable.signin import Person, SignIn

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def app(store):
    signin = SignIn(TOKEN, allowed=None)
    app = create_app(Engine(store), TOKEN, signin=signin)
    app.state.test_signin = signin
    return app


@pytest.fixture
def client(app):
    return TestClient(app)


def as_user(app, email, role="admin"):
    app.state.test_signin.directory.save_user(email, role, access={"all": True})
    return {"Authorization": f"Bearer {app.state.test_signin.session_for(Person(email, 'google', None))['session']}"}


def load(client, name="sales", content=b"id,amount\n1,10\n2,20\n", headers=AUTH):
    r = client.post(f"/api/sources/{name}/uploads", files={"file": (f"{name}.csv", content)}, data={"create": "true"}, headers=headers)
    assert r.status_code < 300, r.text


def said(store):
    return [(e["who"], e["action"], e["was"]) for e in store.list_audit()]


def test_every_call_that_changes_something_is_in_the_log_or_said_not_to_be(app):
    changing = {(m, r.path) for r in app.routes if getattr(r, "path", "").startswith("/api/")
                for m in (r.methods or ()) if m not in ("GET", "HEAD", "OPTIONS")}
    assert changing - set(audit.CHANGES) - audit.QUIET == set()
    assert (set(audit.CHANGES) | audit.QUIET) - changing == set()
    assert not set(audit.CHANGES) & audit.QUIET


def test_every_sentence_can_be_said_with_nothing_in_the_request():
    for method, route in audit.CHANGES:
        p = {name: "7" for name in re.findall(r"{(\w+)}", route)}
        assert audit.entry(method, route, p, None)["action"]


def test_who_changed_what_and_what_it_was(app, client, store):
    ann = as_user(app, "ann@acme.com", "power")
    load(client, headers=ann)
    assert client.put("/api/sources/sales/tags", json={"tags": ["Finance"]}, headers=ann).status_code == 200
    assert client.put("/api/sources/sales/tags", json={"tags": ["finance", "daily"]}, headers=AUTH).status_code == 200
    table = client.get("/api/sources", headers=AUTH).json()[0]["table"]
    assert client.put(f"/api/tables/{table}/key", json={"columns": ["id"]}, headers=ann).status_code == 200
    assert said(store) == [
        ("ann@acme.com", f"Set the natural key of {table} to id", "none"),
        ("API token", "Set the tags of sales to #finance, #daily", "#finance"),
        ("ann@acme.com", "Set the tags of sales to #finance", "none"),
        ("ann@acme.com", "Loaded a file into sales", None)]


def test_a_refused_or_failed_change_is_not_logged(app, client, store):
    reader = as_user(app, "rea@acme.com", "reader")
    load(client)
    n = len(store.list_audit())
    assert client.put("/api/sources/sales/tags", json={"tags": ["x"]}, headers=reader).status_code == 403
    assert client.put("/api/sources/nope/tags", json={"tags": ["x"]}, headers=AUTH).status_code == 404
    assert client.put("/api/sources/sales/tags", json={"tags": 5}, headers=AUTH).status_code == 422
    assert client.put("/api/sources/sales/tags", json={"tags": ["x"]}).status_code == 401
    assert client.post("/api/query", json={"sql": "select 1"}, headers=AUTH).status_code == 200
    assert len(store.list_audit()) == n


def test_users_access_groups_and_models(app, client, store):
    boss = as_user(app, "boss@acme.com")
    load(client)
    assert client.put("/api/sources/sales/tags", json={"tags": ["toys"]}, headers=boss).status_code == 200
    assert client.put("/api/admin/users/bo@acme.com", json={"role": "operator", "access": {"tags": ["toys"]}}, headers=boss).status_code == 200
    assert client.put("/api/admin/users/bo@acme.com", json={"role": "reader", "access": {"all": True, "except": ["toys"]}}, headers=boss).status_code == 200
    got = said(store)
    assert got[1] == ("boss@acme.com", "Set bo@acme.com's role to Developer (sees #toys)", "not a user")
    assert got[0] == ("boss@acme.com", "Set bo@acme.com's role to Read-only (sees everything except #toys)", "Developer, sees #toys")
    group = client.post("/api/groups", json={"name": "nightly", "members": ["sales"], "notify": "it@acme.com"}, headers=boss).json()
    assert client.delete(f"/api/groups/{group['id']}", headers=boss).status_code == 200
    who, action, was = said(store)[0]
    assert action.startswith("Removed group") and was == "nightly: loads sales; no schedule; emails it@acme.com"
    sql = "select s.id, s.amount from sales s"
    assert client.post("/api/models", json={"name": "m", "sql": sql}, headers=boss).status_code == 200
    assert store.list_audit(limit=1)[0]["sql"] == sql
    assert client.delete("/api/models/m", headers=boss).status_code == 200
    assert store.list_audit(limit=1)[0]["was"] == sql


def test_secrets_are_never_in_it():
    secret = "hunter2hunter2"
    body = {"connection": f"postgresql://u:{secret}@h/db", "password": secret, "command": f"curl -H 'X: {secret}'", "curl": secret,
            "secrets": {"secret_1": secret}, "certificate": {"pfx": secret, "passphrase": secret}, "google_token": secret,
            "microsoft_token": secret, "token": secret, "code": secret, "new_password": secret, "url": secret, "fingerprint": secret,
            "parts": [{"command": secret}], "username": secret, "page_url": secret}
    for method, route in audit.CHANGES:
        p = {name: "7" for name in re.findall(r"{(\w+)}", route)}
        assert secret not in str(audit.entry(method, route, p, body)), route


def test_signing_in_is_logged_and_a_wrong_password_too(app, client, store):
    directory = app.state.test_signin.directory
    directory.save_user("pat@acme.com", "reader")
    wrong = client.post("/api/session", json={"provider": "password", "email": "Pat@acme.com", "password": "not it, sorry"})
    assert wrong.status_code >= 400
    assert said(store) == [("pat@acme.com", "Sign-in with a password was refused", None)]
    client.post("/api/session", json={"provider": "password", "email": "stranger@x.com", "password": "not it, sorry"})
    assert len(store.list_audit()) == 1  # anyone can type any address: only real people's are kept


def test_reading_it(app, client, store):
    dev, power = as_user(app, "dev@acme.com", "operator"), as_user(app, "pow@acme.com", "power")
    load(client)
    client.put("/api/sources/sales/tags", json={"tags": ["a_b"]}, headers=power)
    assert client.get("/api/audit", headers=dev).status_code == 403
    r = client.get("/api/audit", headers=power).json()
    assert len(r["entries"]) == 2 and not r["more"]
    first = r["text"].splitlines()
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC  pow@acme.com  Set the tags of sales to #a_b", first[0])
    assert first[1] == "    was: none"
    assert len(client.get("/api/audit?text=pow tags", headers=power).json()["entries"]) == 1
    assert client.get("/api/audit?text=a%25b", headers=power).json()["entries"] == []  # % and _ are just characters
    assert client.get("/api/audit?limit=1", headers=power).json()["more"]
    assert client.get("/api/audit?since=2100-01-01T00:00:00Z", headers=power).json()["entries"] == []


def test_a_log_that_cannot_be_written_does_not_stop_the_change(client, store, monkeypatch):
    load(client)
    monkeypatch.setattr(store, "add_audit", lambda *a, **k: 1 / 0)
    assert client.put("/api/sources/sales/tags", json={"tags": ["x"]}, headers=AUTH).status_code == 200
    assert store.tags_by_source()["sales"] == ["x"]


def test_the_query_window_cannot_read_it(client):
    load(client)
    assert client.post("/api/query", json={"sql": "select * from audit_log"}, headers=AUTH).status_code >= 400
