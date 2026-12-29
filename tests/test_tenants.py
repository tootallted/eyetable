"""Several tenants in one server (tenants.py): one never reaches another's data, whatever it asks for."""

import datetime as dt
import re
from pathlib import Path

import pytest
import sqlalchemy as sa
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eyetable import dbconnect, serving
from eyetable.config import Settings
from eyetable.cubes import FastModels
from eyetable.control import Control, TenantPeople
from eyetable.credentials import OWN_SETTINGS
from eyetable.network import BlockedAddress, Guard, Network, is_public
from eyetable.signin import Person, SignIn
from eyetable.store import CoreStore
from eyetable.users import Directory, UsersError

TOKEN, KEY = "test-token-0123456789", Fernet.generate_key().decode()
MASTER = {"Authorization": f"Bearer {TOKEN}"}


class World:
    """A server with a home tenant and two others, red and blue, each with the same things under the same names."""

    def __init__(self, tmp_path, monkeypatch):
        for name in OWN_SETTINGS:
            monkeypatch.delenv(name, raising=False)
        at = lambda n: f"sqlite:///{(tmp_path / n).as_posix()}.db"  # noqa: E731
        monkeypatch.setenv("EYETABLE_SECRET_KEY", KEY)
        monkeypatch.setenv("EYETABLE_CONTROL_DATABASE_URL", at("control"))
        monkeypatch.setenv("EYETABLE_HOOK_KEY", "home-hook-key")
        self.control = Control(at("control"), KEY)
        self.control.init()
        self.ids = {"home": self.control.add_tenant("Home Co", home=True)["id"]}
        monkeypatch.setattr(FastModels, "start", lambda self: None)  # a refresh in the middle of a test would look like a change
        monkeypatch.setattr(serving, "QueryRunner", lambda store, r, t, l: _Runner(store, None, t))
        for name in ("red", "blue"):
            t = self.control.add_tenant(f"{name.title()} Co")
            self.ids[name] = t["id"]
            url = at(name)
            self.control.set_logins(t["id"], {"main": url, "reader": url, "limited": url, "author": ""}, Fernet.generate_key().decode())
        self.front = SignIn(TOKEN, allowed="listed@home.co")
        self.door = serving.server(Settings(at("home"), "eyetable", "eyetable_raw"), TOKEN,
                                   lambda: SignIn(TOKEN, allowed="listed@home.co"), None, {"requests_per_minute": 100_000,
                                   "auth_failures_per_15_minutes": 100_000, "uploads_per_hour": 100_000}, lambda text: None)
        self.door.tenants.sync()
        self.c = TestClient(self.door)
        self.stores = {n: self.door.tenants.app(i).state.store for n, i in self.ids.items()}
        for name in self.ids:
            people = Directory(self.stores[name], TenantPeople(self.control, self.ids[name]))
            for role in ("power", "operator", "reader"):
                people.save_user(f"{role}@{name}.co", role, access={"all": True})
        Directory(self.stores["home"], TenantPeople(self.control, self.ids["home"])).save_user("ted@home.co", "admin")
        for name in self.ids:
            self.fill(name)

    def as_(self, who, tenant=None):
        h = {"Authorization": f"Bearer {self.front.session_for(Person(who, 'google'))['session']}"}
        return {**h, "X-Eyetable-Tenant": str(self.ids[tenant])} if tenant else h

    def fill(self, name):
        """The same names everywhere, so a mix-up shows; each value says whose it is."""
        c, h = self.c, self.as_("ted@home.co", name)
        r = c.post("/api/sources/ledger/uploads", headers=h, data={"create": "true"}, files={"file": ("l.csv", f"id,what\n1,{name}-secret\n".encode())})
        assert r.status_code == 200, r.text
        assert c.put("/api/sources/ledger/tags", headers=h, json={"tags": [f"{name}tag"]}).status_code == 200
        assert c.post("/api/models", headers=h, json={"name": "m", "sql": "SELECT * FROM ledger"}).status_code == 200
        assert c.post("/api/groups", headers=h, json={"name": f"{name}group", "members": ["ledger"]}).status_code == 200
        assert c.post("/api/jumps", headers=h, json={"name": f"{name}jump", "host": f"{name}.example.com", "port": 22, "username": "u"}).status_code == 200
        r = c.post("/api/models/m/api", headers=h, json={"enabled": True, "dimensions": ["ledger_what"]})
        assert r.status_code == 200, r.text
        assert self.door.tenants.app(self.ids[name]).state.fast_models.refresh_due() == 1


class _Runner(serving.QueryRunner):
    pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    yield w
    w.door.tenants.stop()


def others(text, mine):
    return [n for n in ("home", "red", "blue") if n != mine and (f"{n}-secret" in text or f"{n}tag" in text or f"{n}group" in text or f"{n}jump" in text)]


def every_call(w):
    """Every API route there is, with this world's ids filled in."""
    ids = {"name": "ledger", "table": "ledger__data", "tag": "redtag", "group_id": "1", "run_id": "1", "dest_id": "eyetable",
           "job_id": "x", "item_id": "x", "flow_id": "x", "email": "power@red.co", "customer_id": "1", "tenant_id": str(w.ids["red"]), "token_id": "1"}
    for route in w.door.tenants.home.routes:
        path = getattr(route, "path", "")
        if path.startswith("/api/") or path == "/hook":
            for method in sorted(route.methods - {"HEAD"}):
                yield method, path, re.sub(r"\{(\w+)\}", lambda m: ids.get(m.group(1), "1") if "/models/" not in path else "m", path)


# -- the break-in test ------------------------------------------------------------------


@pytest.mark.parametrize("role", ["power", "operator", "reader"])
def test_no_call_answers_with_another_tenants_data(world, role):
    """Everyone asks for everything, plainly and while claiming to be another tenant."""
    w = world
    tried = 0
    before = {n: _snapshot(w.stores[n]) for n in ("home", "blue")}
    for method, route, path in every_call(w):
        body = {"json": {}} if method in ("POST", "PUT") else {}
        r = w.c.request(method, path, headers=w.as_(f"{role}@red.co"), follow_redirects=False, **body)
        assert not others(r.text, "red"), (method, path)
        for claim in ("blue", "home"):
            r = w.c.request(method, path, headers=w.as_(f"{role}@red.co", claim), follow_redirects=False, **body)
            assert not others(r.text, "red"), (method, path, claim)
            neutral = route in ("/api/health", "/api/signin", "/api/password/forgot", "/api/password/reset") or (method, route) == ("POST", "/api/session")
            assert neutral or r.status_code == 403 or route in ("/hook", "/api/hook"), (method, path, claim, r.status_code)
        tried += 3
    assert tried > 300
    assert {n: _snapshot(w.stores[n]) for n in before} == before  # and nothing of the others' changed


def _snapshot(store):
    with store.db.connect() as conn:
        return {t: sorted(map(repr, conn.execute(sa.text(f'SELECT * FROM "{t}"')).all())) for t in sorted(sa.inspect(store.db).get_table_names())}


def test_each_tenant_sees_its_own_and_only_its_own(world):
    w = world
    for name in w.ids:
        for h in (w.as_(f"power@{name}.co"), w.as_("ted@home.co", name)):
            r = w.c.post("/api/query", headers=h, json={"sql": "SELECT * FROM ledger"})
            assert f"{name}-secret" in r.text and not others(r.text, name)
            for path in ("/api/tags", "/api/groups", "/api/schema", "/api/runs", "/api/sources", "/api/models"):
                r = w.c.get(path, headers=h)
                assert r.status_code == 200 and not others(r.text, name), path
            assert [j["name"] for j in w.c.get("/api/jumps", headers=h).json()] == [f"{name}jump"]
        assert w.c.get("/api/session", headers=w.as_(f"power@{name}.co")).json()["tenant"]["id"] == w.ids[name]
        assert w.c.get("/api/session", headers=w.as_(f"power@{name}.co")).json()["tenants"] == []  # who else is here isn't theirs to know


def test_a_tenants_eyetable_checks_for_itself(world):
    """Even if the front door sent a request to the wrong place, the eyetable there wouldn't answer it."""
    w = world
    for name, i in w.ids.items():
        direct = TestClient(w.door.tenants.app(i))
        for other in w.ids:
            r = direct.get("/api/sources", headers=w.as_(f"power@{other}.co"))
            assert r.status_code == (200 if other == name else 401)
        token = w.control.add_token(w.ids["red"], "etl", "power")
        assert direct.get("/api/sources", headers={"Authorization": f"Bearer {token}"}).status_code == (200 if name == "red" else 401)


def test_kept_totals_and_row_limits_are_each_tenants_own(world):
    w = world
    ask = {"json": {"dimensions": ["ledger_what"], "measures": []}}
    for name in w.ids:
        r = w.c.post("/api/models/m/query", headers=w.as_(f"reader@{name}.co"), **ask).json()
        assert r["rows"] == [[f"{name}-secret"]] and r["as_of"]
    red = w.as_("power@red.co")
    assert w.c.put("/api/models/m/limits", headers=red, json={"fields": ["ledger_what"]}).status_code == 200
    assert w.c.post("/api/models/m/query", headers=w.as_("reader@red.co"), **ask).json()["rows"] == []
    assert w.c.post("/api/models/m/query", headers=w.as_("reader@blue.co"), **ask).json()["rows"] == [["blue-secret"]]
    rules = {"json": {"rules": [{"ledger_what": None}]}}
    assert w.c.put("/api/models/m/limits/reader@red.co", headers=red, **rules).status_code == 200
    assert w.c.put("/api/models/m/limits/reader@blue.co", headers=red, **rules).status_code == 404  # someone else's person
    assert [p["email"] for p in w.c.get("/api/models/m/limits", headers=red).json()["people"]] == ["operator@red.co", "reader@red.co"]


def test_a_data_key_opens_only_its_own_tenant(world):
    w = world
    keys, at = {}, {}
    for name in w.ids:
        h = w.as_(f"reader@{name}.co")
        keys[name] = w.c.post("/api/data-keys", headers=h, json={"name": "Power BI"}).json()["key"]
        at[name] = w.c.get("/api/data-keys", headers=h).json()["odata"].replace("http://testserver", "")
    assert at["home"] == "/api/odata" and at["red"].startswith("/t/") and at["red"] != at["blue"]
    for name in w.ids:
        for other in w.ids:
            r = w.c.get(f"{at[name]}/ledger", headers={"Authorization": f"Bearer {keys[other]}"})
            assert r.status_code == (200 if name == other else 401), (name, other)
            assert not others(r.text, name)
            if name == other:
                assert f"{name}-secret" in r.text and f"{at[name]}/$metadata" in r.text
        ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "query_data", "arguments": {"name": "m", "group_by": ["ledger_what"]}}}
        r = w.c.post(at[name].replace("odata", "mcp"), headers={"Authorization": f"Bearer {keys[name]}"}, json=ask)
        assert f"{name}-secret" in r.text and not others(r.text, name)
    # given another tenant instead: their key and what they were given stay behind, gone
    assert w.c.put("/api/admin/users/reader@red.co/tenants", headers=w.as_("ted@home.co"), json={"tenants": [{"tenant_id": w.ids["blue"], "role": "reader"}]}).status_code == 200
    assert w.stores["red"].list_data_keys("reader@red.co") == []
    assert w.c.get(at["red"], headers={"Authorization": f"Bearer {keys['red']}"}).status_code == 401


def test_published_models_and_their_keys(world):
    w = world
    links = {n: w.c.get("/api/models/m", headers=w.as_("ted@home.co", n)).json()["api"] for n in w.ids}
    assert links["home"]["path"] == "/api/models/m/rows" and links["red"]["path"].startswith("/t/")
    for name in w.ids:
        for other in w.ids:
            r = w.c.get(links[name]["path"], params={"key": links[other]["key"]})
            assert (r.status_code == 200) == (name == other) and (f"{name}-secret" in r.text) == (name == other)
    code = links["red"]["path"].split("/")[2]
    for path in (f"/t/{code}/api/sources", f"/t/{code}/hook", f"/t/{code}/api/models/m/../../sources", "/t/000000000000/api/models/m/rows",
                 f"/t/{code}//api/models/m/rows", f"/t/{code}/api/models/m/rows/"):
        assert w.c.get(path, headers=w.as_("power@red.co")).status_code == 404, path
    assert w.c.get(links["blue"]["path"], headers=w.as_("power@red.co")).status_code == 401  # a sign-in opens only its own


def test_api_tokens_and_webhooks_are_a_tenants_own(world):
    w = world
    h = w.as_("ted@home.co", "red")
    token = w.c.post("/api/admin/tokens", headers=h, json={"name": "etl", "role": "power"}).json()["token"]
    assert token not in w.c.get("/api/admin/tokens", headers=h).text and w.c.get("/api/admin/tokens", headers=w.as_("ted@home.co", "blue")).json() == []
    mine = {"Authorization": f"Bearer {token}"}
    assert "red-secret" in w.c.post("/api/query", headers=mine, json={"sql": "SELECT * FROM ledger"}).text
    assert "red-secret" in w.c.post("/api/query", headers={**mine, "X-Eyetable-Tenant": str(w.ids["blue"])}, json={"sql": "SELECT * FROM ledger"}).text
    assert w.c.get("/api/admin/users", headers=mine).status_code == 403
    looker = {"Authorization": f"Bearer {w.control.add_token(w.ids['red'], 'bi', 'reader')}"}
    assert w.c.get("/api/sources", headers=looker).status_code == 200
    assert w.c.post("/api/sources/ledger/reload", headers=looker, json={}).status_code == 403
    run = {"source": "nightly", "target_table": "t", "status": "succeeded", "rows_written": 5}
    assert w.c.post("/hook", params={"key": token}, json=run).status_code == 201
    assert w.c.post("/hook", headers={"X-Hook-Key": "home-hook-key"}, json={**run, "source": "homejob"}).status_code == 201
    assert w.c.post("/hook", headers={"X-Hook-Key": looker["Authorization"][7:]}, json=run).status_code == 401
    jobs = {n: {r["source"] for r in w.c.get("/api/runs", headers=w.as_("ted@home.co", n)).json()["runs"]} - {"ledger"} for n in w.ids}
    assert jobs == {"home": {"webhook - homejob"}, "red": {"webhook - nightly"}, "blue": set()}
    token_id = w.c.get("/api/admin/tokens", headers=h).json()[0]["id"]
    assert w.c.delete(f"/api/admin/tokens/{token_id}", headers=w.as_("ted@home.co", "blue")).status_code == 404
    assert w.c.delete(f"/api/admin/tokens/{token_id}", headers=h).status_code == 200
    assert w.c.get("/api/sources", headers=mine).status_code == 401


# -- people -----------------------------------------------------------------------------


def give(w, email, **roles):
    return w.c.put(f"/api/admin/users/{email}/tenants", headers=w.as_("ted@home.co"),
                   json={"tenants": [{"tenant_id": w.ids[n], "role": r} for n, r in roles.items()]})


def test_people_are_given_tenants_one_by_one(world):
    w = world
    red, blue = w.as_("ted@home.co", "red"), w.as_("ted@home.co", "blue")
    listed = lambda h: {u["email"]: u for u in w.c.get("/api/admin/users", headers=h).json()["users"]}  # noqa: E731
    assert set(listed(red)) == {"ted@home.co", "power@red.co", "operator@red.co", "reader@red.co"}
    for method, path in (("DELETE", "/api/admin/users/power@red.co"), ("POST", "/api/admin/users/power@red.co/reset-password")):
        assert w.c.request(method, path, headers=blue, **({"json": {}} if method == "POST" else {})).status_code == 404

    # added to a second one: another role there, what they see chosen afresh, and the first left alone
    w.control.set_password("power@red.co", "a-hash", False)
    r = w.c.put("/api/admin/users/power@red.co", headers=blue, json={"role": "reader"})
    assert r.status_code == 200 and r.json()["invitation"] == {"emailed": False, "already": True}
    assert w.control.get_password("power@red.co") | {"password_hash": "a-hash", "must_change_password": False} == w.control.get_password("power@red.co")
    assert (listed(red)["power@red.co"]["role"], listed(blue)["power@red.co"]["role"]) == ("power", "reader")
    assert listed(blue)["power@red.co"]["sees_nothing"]
    me = w.c.get("/api/session", headers=w.as_("power@red.co", "blue")).json()
    assert me["tenant"]["label"] == "Blue Co" and me["role"] == "reader" and me["sees_nothing"]
    assert [t["name"] for t in me["tenants"]] == ["Blue Co", "Red Co"]  # theirs, and not the home one
    assert w.c.post("/api/sources/ledger/reload", headers=w.as_("power@red.co", "blue"), json={}).status_code == 403  # read-only there
    assert "red-secret" in w.c.get("/api/sources/ledger/preview", headers=w.as_("power@red.co", "red")).text

    # taken away from one, they keep the other; from the last, they're gone
    assert w.c.delete("/api/admin/users/power@red.co", headers=red).status_code == 200
    assert w.c.get("/api/sources", headers=w.as_("power@red.co", "red")).status_code == 403
    assert w.c.get("/api/session", headers=w.as_("power@red.co")).json()["tenant"]["label"] == "Blue Co"
    assert w.c.delete("/api/admin/users/power@red.co", headers=blue).status_code == 200
    assert not w.control.knows("power@red.co") and w.c.get("/api/sources", headers=w.as_("power@red.co")).status_code == 401


def test_giving_someone_exactly_these_tenants(world):
    w = world
    session = w.as_("operator@red.co")
    assert give(w, "operator@red.co", blue="operator").status_code == 200
    me = w.c.get("/api/session", headers=session).json()  # at once, in the session they have
    assert me["tenant"]["name"] == "Blue Co" and me["sees_nothing"]  # what they saw in red says nothing about blue
    assert give(w, "reader@red.co", red="reader", blue="Power user").status_code == 200
    assert "red-secret" in w.c.get("/api/sources/ledger/preview", headers=w.as_("reader@red.co", "red")).text  # as before
    members = w.c.get("/api/admin/users", headers=w.as_("ted@home.co")).json()["members"]
    assert members["reader@red.co"] == {str(w.ids["red"]): "reader", str(w.ids["blue"]): "power"}
    assert give(w, "ted@home.co", red="reader").status_code == 409  # a super admin has them all
    assert give(w, "reader@red.co").status_code == 400 and give(w, "nobody@x.co", red="reader").status_code == 404
    assert give(w, "reader@red.co", red="admin").status_code == 400
    assert w.c.put("/api/admin/users/reader@red.co/tenants", headers=w.as_("ted@home.co"),
                   json={"tenants": [{"tenant_id": 999, "role": "reader"}]}).status_code == 404
    assert w.control.roles_of("reader@red.co") == {w.ids["red"]: "reader", w.ids["blue"]: "power"}  # none of those changed anything
    # disabled: everywhere at once, and still so after their tenants change
    w.control.set_user_disabled("reader@red.co", True)
    assert give(w, "reader@red.co", red="reader").status_code == 200
    assert w.c.get("/api/sources", headers=w.as_("reader@red.co")).status_code == 401
    # a super admin who no longer is one has only the tenant it was done in
    people = Directory(w.stores["red"], TenantPeople(w.control, w.ids["red"]))
    people.save_user("operator@red.co", "admin")
    assert w.control.roles_of("operator@red.co") == {} and "home-secret" in w.c.get("/api/sources/ledger/preview", headers=session).text
    people.save_user("operator@red.co", "reader")
    assert w.control.roles_of("operator@red.co") == {w.ids["red"]: "reader"}


def test_a_customers_other_tenants_stay_out_of_reach(world):
    """Red Co has a dev and a prod. Someone given only dev isn't told there's a prod, and can't open it by asking."""
    w = world
    boss = w.as_("ted@home.co")
    for tenant, name in (("red", "Prod"), ("blue", "Dev")):
        assert w.c.put(f"/api/admin/tenants/{w.ids[tenant]}", headers=boss, json={"name": name, "customer": "Red Co"}).status_code == 200
    got = w.c.get("/api/admin/tenants", headers=boss).json()
    assert [t["label"] for t in got["tenants"]] == ["Home Co", "Red Co \u00b7 Dev", "Red Co \u00b7 Prod"]
    assert {c["name"]: len(c["tenants"]) for c in got["customers"]} == {"Home Co": 1, "Red Co": 2, "Blue Co": 0}
    dev = "power@blue.co"
    me = w.c.get("/api/session", headers=w.as_(dev)).json()
    assert me["tenant"]["label"] == "Red Co \u00b7 Dev" and me["tenants"] == [] and "Prod" not in str(me) and me["bill"] is False
    for method, route, path in every_call(w):
        r = w.c.request(method, path, headers=w.as_(dev), **({"json": {}} if method in ("POST", "PUT") else {}))
        said = r.text.replace("#redtag", "")  # it was in the address: "no source is tagged #redtag"
        assert not others(said, "blue") and "Prod" not in said, (method, path)
    refused = {w.c.get("/api/sources", headers={**w.as_(dev), "X-Eyetable-Tenant": str(i)}).text for i in (w.ids["red"], w.ids["home"], 999)}
    assert len(refused) == 1 and "given" in refused.pop()  # the same whether it's there or not
    # given both, they choose
    assert give(w, dev, red="reader", blue="power").status_code == 200
    assert [t["name"] for t in w.c.get("/api/session", headers=w.as_(dev)).json()["tenants"]] == ["Dev", "Prod"]
    for tenant in ("red", "blue"):
        Directory(w.stores[tenant], TenantPeople(w.control, w.ids[tenant])).save_user(dev, "power")
        r = w.c.get("/api/sources/ledger/preview", headers=w.as_(dev, tenant))
        assert f"{tenant}-secret" in r.text and not others(r.text, tenant)
    # with dev paused, they start in prod
    assert w.c.put(f"/api/admin/tenants/{w.ids['blue']}", headers=boss, json={"paused": True}).status_code == 200
    assert "red-secret" in w.c.get("/api/sources/ledger/preview", headers=w.as_(dev)).text


@pytest.mark.parametrize("claim", ["red", "blue"])
def test_someone_with_two_tenants_gets_only_the_one_they_asked_for(world, claim):
    w = world
    assert give(w, "power@red.co", red="power", blue="power").status_code == 200
    before = {n: _snapshot(w.stores[n]) for n in w.ids if n != claim}
    for method, route, path in every_call(w):
        body = {"json": {}} if method in ("POST", "PUT") else {}
        r = w.c.request(method, path, headers=w.as_("power@red.co", claim), follow_redirects=False, **body)
        said = r.text.replace("#redtag", "")  # it was in the address: "no source is tagged #redtag"
        assert not others(said, claim), (method, path)
        r = w.c.request(method, path, headers=w.as_("power@red.co", "home"), follow_redirects=False, **body)
        assert not others(r.text, "nobody"), (method, path)
    assert {n: _snapshot(w.stores[n]) for n in before} == before


def test_customers_and_the_names_of_their_tenants(world):
    w = world
    c = w.control
    dev = c.add_tenant("Dev", customer="acme")
    prod = c.add_tenant("Prod", customer="Acme")
    assert prod["customer_id"] == dev["customer_id"] and prod["label"] == "acme \u00b7 Prod"
    assert c.add_tenant("Prod", customer="Globex")["label"] == "Globex \u00b7 Prod"  # the same name, another customer
    with pytest.raises(UsersError, match="already has a tenant"):
        c.add_tenant("prod", customer="Acme")
    assert c.find_tenant("Acme / dev")["id"] == c.find_tenant("dev")["id"] == dev["id"]
    assert c.find_tenant("globex")["label"] == "Globex \u00b7 Prod" and c.find_tenant("nothing") is None
    for unclear in ("prod", "acme"):
        with pytest.raises(UsersError, match="which one"):
            c.find_tenant(unclear)
    boss, red = w.as_("ted@home.co"), next(x for x in c.list_customers() if x["name"] == "Red Co")
    assert w.c.put(f"/api/admin/customers/{red['id']}", headers=boss, json={"name": "Crimson"}).json()["name"] == "Crimson"
    assert c.tenant(w.ids["red"])["label"] == "Crimson"  # its only tenant goes by its name, still
    assert w.c.put(f"/api/admin/customers/{red['id']}", headers=boss, json={"name": "Acme"}).status_code == 409
    assert w.c.delete(f"/api/admin/customers/{red['id']}", headers=boss).status_code == 409  # it has a tenant
    new = w.c.post("/api/admin/customers", headers=boss, json={"name": "Initech"}).json()
    assert w.c.delete(f"/api/admin/customers/{new['id']}", headers=boss).status_code == 200
    assert w.c.put(f"/api/admin/tenants/{w.ids['home']}", headers=boss, json={"customer": "Acme"}).status_code == 409
    with pytest.raises(UsersError, match="already has a tenant"):
        c.give_to_customer(c.find_tenant("Globex")["id"], "Acme")


def older_directory(url):
    """The directory as it was when a person belonged to one tenant, and a tenant was a customer."""
    from eyetable.store import UTCDateTime as When

    m, C, I, S = sa.MetaData(), sa.Column, sa.Integer, sa.String(80)
    users = sa.Table("users", m, C("email", S, primary_key=True), C("role", S, nullable=False), C("name", S), C("created_at", When()), C("updated_at", When()),
                     C("last_sign_in_at", When()), C("last_provider", S), C("disabled", sa.Boolean), C("password_hash", S), C("must_change_password", sa.Boolean),
                     C("password_set_at", When()), C("access", sa.JSON(none_as_null=True)), C("tenant_id", I, index=True))
    tenants = sa.Table("tenants", m, C("id", I, primary_key=True, autoincrement=True), C("code", S, nullable=False, unique=True), C("name", S, nullable=False, unique=True),
                       C("home", sa.Boolean, nullable=False), C("status", S, nullable=False), C("logins", sa.JSON(none_as_null=True)), C("secret_key", S),
                       C("allow", sa.JSON(none_as_null=True)), C("created_at", When(), nullable=False), C("updated_at", When(), nullable=False))
    prices = lambda: (C("base_cents", I, nullable=False), C("included", I, nullable=False), C("extra_cents", I, nullable=False))  # noqa: E731
    plans = sa.Table("billing_plans", m, C("tenant_id", I, primary_key=True, autoincrement=False), *prices(), C("notice_days", I, nullable=False),
                     C("cancelled_at", When()), C("cancelled_by", S), C("last_day", sa.Date), C("updated_at", When(), nullable=False))
    months = sa.Table("billing_months", m, C("tenant_id", I, primary_key=True, autoincrement=False), C("month", S, primary_key=True), C("sources", I, nullable=False), *prices())
    engine = sa.create_engine(url)
    m.create_all(engine)
    now = dt.datetime.now(dt.timezone.utc)
    row = lambda name, home=False: {"code": name, "name": name, "home": home, "status": "active", "created_at": now, "updated_at": now}  # noqa: E731
    cents = {"base_cents": 100, "included": 1, "extra_cents": 5}
    with engine.begin() as conn:
        for t in (row("Red Co"), row("Home Co", True)):
            conn.execute(sa.insert(tenants).values(**t))
        for email, role, tenant, access in (("ted@home.co", "admin", None, None), ("p@red.co", "power", 1, None), ("r@red.co", "reader", 1, {"tags": ["x"]})):
            conn.execute(sa.insert(users).values(email=email, role=role, tenant_id=tenant, access=access, password_hash="h", created_at=now, updated_at=now))
        conn.execute(sa.insert(plans).values(tenant_id=1, notice_days=60, updated_at=now, **cents))
        conn.execute(sa.insert(months).values(tenant_id=1, month="2026-12", sources=4, **cents))
    engine.dispose()


def upgraded(url):
    older_directory(url)
    for _ in range(2):  # the second time there's nothing to do
        c = Control(url, KEY)
        c.init()
    assert [(t["label"], t["customer"], t["users"]) for t in c.list_tenants()] == [("Home Co", "Home Co", 0), ("Red Co", "Red Co", 2)]
    red = c.find_tenant("Red Co")
    assert c.roles_of("p@red.co") == {red["id"]: "power"} and c.roles_of("ted@home.co") == {} and c.account("ted@home.co") == "admin"
    people = TenantPeople(c, red["id"])
    assert people.get_user_access("r@red.co") == {"tags": ["x"]} and people.get_user_role("r@red.co") == "reader"
    assert c.get_password("r@red.co")["password_hash"] == "h"
    assert c.billing_plan(red["customer_id"])["notice_days"] == 60 and c.billing_history(red["customer_id"])[0]["sources"] == 4
    dev = c.add_tenant("Dev", customer="Red Co")
    c.assign("r@red.co", {red["id"]: "reader", dev["id"]: "operator"})
    c.add_customer("Another")  # numbered after the ones that were there
    return c


def test_a_directory_from_before_customers_had_tenants(tmp_path):
    upgraded(f"sqlite:///{(tmp_path / 'old').as_posix()}.db")


def test_inviting_and_signing_in_with_a_password(world):
    w = world
    r = w.c.put("/api/admin/users/new@red.co", headers=w.as_("ted@home.co", "red"), json={"role": "reader", "access": {"tags": ["redtag"]}})
    temp = r.json()["invitation"]["temporary_password"]
    r = w.c.post("/api/session", json={"provider": "password", "email": "new@red.co", "password": temp, "new_password": "a long new one 42"})
    h = {"Authorization": f"Bearer {r.json()['session']}"}
    assert "red-secret" in w.c.get("/api/sources/ledger/preview", headers=h).text
    assert w.c.put("/api/admin/users/x@blue.co", headers=w.as_("ted@home.co", "blue"),
                   json={"role": "reader", "access": {"tags": ["redtag"]}}).status_code == 400  # another tenant's tag


def test_the_older_list_in_env_opens_only_the_home_eyetable(world):
    w = world
    h = w.as_("listed@home.co")
    assert "home-secret" in w.c.get("/api/sources/ledger/preview", headers=h).text
    assert "home-secret" in w.c.get("/api/sources/ledger/preview", headers={**h, "X-Eyetable-Tenant": str(w.ids["red"])}).text
    assert TestClient(w.door.tenants.app(w.ids["red"])).get("/api/sources", headers=h).status_code == 401
    Directory(w.stores["red"], TenantPeople(w.control, w.ids["red"])).save_user("listed@home.co", "reader", access={"all": True})
    assert "red-secret" in w.c.get("/api/sources/ledger/preview", headers=h).text  # now they're red's
    w.control.set_user_disabled("listed@home.co", True)
    assert w.c.get("/api/sources", headers=h).status_code == 401


def test_only_super_admins_choose_a_tenant(world):
    w = world
    assert "blue-secret" in w.c.get("/api/sources/ledger/preview", headers={**MASTER, "X-Eyetable-Tenant": str(w.ids["blue"])}).text
    assert "home-secret" in w.c.get("/api/sources/ledger/preview", headers=MASTER).text
    for bad in ("999", "x", "-1", "1 OR 1=1"):
        assert w.c.get("/api/sources", headers={**MASTER, "X-Eyetable-Tenant": bad}).status_code == 404
    for path in ("/api/admin/tenants", "/api/admin/users", "/api/admin/tokens"):
        assert w.c.get(path, headers=w.as_("power@red.co")).status_code == 403
    r = w.c.options("/api/sources", headers={"Origin": "https://tootallted.github.io", "Access-Control-Request-Method": "GET",
                                             "Access-Control-Request-Headers": "x-eyetable-tenant"})
    assert r.status_code == 200
    r = w.c.get("/api/sources", headers={**w.as_("power@red.co", "blue"), "Origin": "https://tootallted.github.io"})
    assert r.status_code == 403 and r.headers["access-control-allow-origin"]  # so the page can say why


def test_the_page_can_say_which_tenant_it_shows(world):
    """What the bar across the top is made from: the tenant, and for a super admin only, the ones to switch to."""
    w = world
    home = w.c.get("/api/session", headers=MASTER).json()
    assert home["tenant"]["home"] and len(home["tenants"]) > 1
    blue = w.c.get("/api/session", headers={**MASTER, "X-Eyetable-Tenant": str(w.ids["blue"])}).json()["tenant"]
    assert blue["id"] == w.ids["blue"] and not blue["home"]
    assert blue["name"] in [t["name"] for t in home["tenants"]]
    red = w.c.get("/api/session", headers=w.as_("power@red.co")).json()
    assert red["tenant"]["id"] == w.ids["red"] and len(red.get("tenants") or []) <= 1
    assert blue["name"] not in str(red)
    pages = Path(__file__).parent.parent / "docs" / "source_management"
    texts = [(pages / p).read_text(encoding="utf-8") for p in ("index.html", "admin.html")]
    assert all('id="tenant-bar"' in t for t in texts)
    colours = [re.search(r"TENANT_COLOURS = (\[.*?\]);", t).group(1) for t in texts]
    assert colours[0] == colours[1]  # a tenant looks the same on both


def test_pausing_a_tenant_stops_it_and_only_it(world):
    w = world
    app = w.door.tenants.app(w.ids["red"])
    assert w.c.put(f"/api/admin/tenants/{w.ids['red']}", headers=MASTER, json={"paused": True}).json()["status"] == "paused"
    assert app.state.group_runner._stop.is_set() and w.door.tenants.app(w.ids["red"]) is None
    r = w.c.get("/api/sources", headers=w.as_("power@red.co"))
    assert r.status_code == 403 and "paused" in r.text
    assert w.c.get("/api/sources", headers=w.as_("power@blue.co")).status_code == 200
    w.c.put(f"/api/admin/tenants/{w.ids['red']}", headers=MASTER, json={"paused": False})
    assert "red-secret" in w.c.get("/api/sources/ledger/preview", headers=w.as_("power@red.co")).text
    assert w.c.put(f"/api/admin/tenants/{w.ids['home']}", headers=MASTER, json={"paused": True}).status_code == 409
    assert w.c.delete(f"/api/admin/tenants/{w.ids['red']}", headers=MASTER).status_code == 409  # it has data


def test_a_tenant_without_an_eyetable_yet(world):
    w = world
    r = w.c.post("/api/admin/tenants", headers=MASTER, json={"name": "Green Co"})
    assert r.status_code == 409 and "EYETABLE_PROVISION_DATABASE_URL" in r.text  # on the list, for when it's set
    green = next(t for t in w.control.list_tenants() if t["name"] == "Green Co")
    w.control.assign("reader@red.co", {green["id"]: "reader"})
    r = w.c.get("/api/sources", headers=w.as_("reader@red.co"))
    assert r.status_code == 503 and "isn't set up yet" in r.text
    assert w.c.delete(f"/api/admin/tenants/{green['id']}", headers=MASTER).status_code == 409
    w.control.assign("reader@red.co", {w.ids["red"]: "reader"})
    assert w.c.delete(f"/api/admin/tenants/{green['id']}", headers=MASTER).status_code == 200


def test_one_tenant_that_cant_start_doesnt_stop_the_rest(world):
    w = world
    w.control.set_logins(w.ids["blue"], {"main": "sqlite:////nowhere/at/all.db", "reader": "", "limited": "", "author": ""}, KEY)
    w.door.tenants._halt(w.door.tenants._apps.pop(w.ids["blue"]))
    w.door.tenants.sync()
    assert w.c.get("/api/sources", headers=w.as_("power@blue.co")).status_code == 503
    assert w.c.get("/api/sources", headers=w.as_("power@red.co")).status_code == 200


# -- what's kept apart ------------------------------------------------------------------


def test_each_has_its_own_key_and_none_of_the_servers_settings(world, monkeypatch, tmp_path):
    w = world
    keys = {n: w.stores[n].secret_key for n in w.ids}
    assert len(set(keys.values())) == 3 and keys["home"] == KEY
    with w.control.db.connect() as conn:
        held = str(conn.execute(sa.select(w.control.tenants)).all())
    assert keys["red"] not in held and "red.db" not in held  # only encrypted
    h = w.as_("power@red.co")
    monkeypatch.setenv("HOME_PASSWORD", "hush")
    w.stores["home"].approve_env(["HOME_PASSWORD"])
    r = w.c.post("/api/curl/inspect", headers=h, json={"curl": "curl https://example.com/${HOME_PASSWORD}"})
    assert "hush" not in r.text
    (tmp_path / "x.csv").write_text("id\n1\n")
    assert w.c.post("/api/files/match", headers=h, json={"folder": str(tmp_path), "pattern": "*.csv"}).status_code == 400
    assert w.c.put("/api/sources/ledger/settings", headers=h, json={"folder": str(tmp_path), "pattern": "*.csv"}).status_code == 400
    assert str(tmp_path) not in w.c.get("/api/sources/ledger/file-location", headers=h).text


@pytest.mark.parametrize("address,ok", [
    ("8.8.8.8", True), ("2606:4700::1111", True), ("127.0.0.1", False), ("10.1.2.3", False), ("192.168.0.4", False), ("172.20.0.1", False),
    ("169.254.169.254", False), ("100.101.102.103", False), ("0.0.0.0", False), ("::1", False), ("::ffff:127.0.0.1", False), ("fd00::1", False),
    ("fe80::1%eth0", False), ("64:ff9b::7f00:1", False), ("2002:7f00:1::", False), ("224.0.0.1", False)])
def test_public_addresses(address, ok):
    assert is_public(address) is ok


def test_a_tenants_sources_cant_reach_the_servers_own_network(world, monkeypatch):
    import http.server
    import threading

    class Inside(http.server.BaseHTTPRequestHandler):
        asked: list = []

        def do_GET(self):  # noqa: N802
            Inside.asked.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'[{"inside": "network"}]')

        def log_message(self, *a):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Inside)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_port
    w = world
    try:
        red = w.as_("power@red.co")
        for host in ("127.0.0.1", "localhost", "[::1]", "0x7f000001", "2130706433", "127.1"):
            r = w.c.post("/api/curl/inspect", headers=red, json={"curl": f"curl http://{host}:{port}/a"})
            assert r.status_code == 400 and "network" not in r.text.replace("network error", ""), (host, r.text)
        for conn in (f"postgresql://u:p@127.0.0.1:{port}/db", "sqlite:////etc/passwd", "sqlite:///home.db", f"postgresql://u:p@example.com/db?host=127.0.0.1&port={port}",
                     "postgresql://u:p@/db?host=/var/run/postgresql", "postgresql://u:p@example.com,127.0.0.1/db", "postgresql://u:p@example.com/db?service=x",
                     "mysql://u:p@example.com/db?read_default_file=/etc/my.cnf", "mssql+pyodbc://u:p@example.com/db?odbc_connect=x"):
            r = w.c.post("/api/db/inspect", headers=red, json={"connection": conn})
            assert r.status_code == 400, (conn, r.text)
            r = w.c.post("/api/destinations/test", headers=red, json={"connection": conn})
            assert r.status_code >= 400 or r.json()["ok"] is False, (conn, r.text)
        r = w.c.post("/api/jumps/redjump/test", headers=red, json={})
        w.c.put("/api/jumps/redjump", headers=red, json={"host": "127.0.0.1", "port": port, "username": "u"})
        r = w.c.post("/api/jumps/redjump/test", headers=red, json={})
        assert "private address" in r.text, r.text
        assert Inside.asked == []
        # a name that pointed somewhere public when it was checked, and here when it's used
        seen = iter(["93.184.216.34"])
        import socket

        real = socket.getaddrinfo
        monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **k: [(2, 1, 6, "", (next(seen, "127.0.0.1"), port))] if host == "rebind.test" else real(host, *a, **k))
        guard = Guard()
        assert guard.check("rebind.test", port) == ["93.184.216.34"]
        with pytest.raises(BlockedAddress):
            guard.check("rebind.test", port)
        # redirects are checked too: a public site can't send the server inside
        client = Network(guard=Guard([f"localhost:{port}"])).http_client(follow_redirects=True)
        assert client.get(f"http://localhost:{port}/ok").status_code == 200  # allowed by a super admin, by that name and port
        with pytest.raises(Exception, match="private address"):
            client.get(f"http://127.0.0.1:{port}/no")
        assert Inside.asked == ["/ok"]
        # allowed for red, by a super admin: red's sources reach it, and blue's still don't
        assert w.c.put(f"/api/admin/tenants/{w.ids['red']}", headers=MASTER, json={"allow": [f"localhost:{port}"]}).status_code == 200
        assert "network" in w.c.post("/api/curl/inspect", headers=red, json={"curl": f"curl http://localhost:{port}/b"}).text
        assert w.c.post("/api/curl/inspect", headers=w.as_("power@blue.co"), json={"curl": f"curl http://localhost:{port}/c"}).status_code == 400
        assert Inside.asked == ["/ok", "/b"]
    finally:
        server.shutdown()


def test_connection_strings_a_tenant_cant_use():
    ok = "Driver={ODBC Driver 18 for SQL Server};Server=tcp:db.example.com,1433;Database=d;Uid=u;Encrypt=yes"
    assert dbconnect.tenant_address({"odbc": ok}) == ("db.example.com", 1433)
    for bad in ("Trusted_Connection=yes", "FileDSN=c:\\x.dsn", "DSN=x", "SaveFile=c:\\x", "AttachDBFilename=c:\\x.mdf", "Failover_Partner=127.0.0.1",
                "Server=127.0.0.1", "Address=127.0.0.1", "Authentication=ActiveDirectoryIntegrated", "Authentication=ActiveDirectoryMsi"):
        with pytest.raises(dbconnect.ConnectionError_):
            dbconnect.tenant_address({"odbc": f"{ok};{bad}"})
    with pytest.raises(dbconnect.ConnectionError_, match="ODBC Driver 18"):
        dbconnect.tenant_address({"odbc": "Driver={SQLite3};Database=/etc/x"})


def test_the_directory_refuses_nonsense(world):
    c = world.control
    for bad in ("", " ", "red co", "x" * 81):
        with pytest.raises(UsersError):
            c.add_tenant(bad)
    for bad in ("localhost", ":5", "h:0", "h:x"):
        with pytest.raises(UsersError):
            c.allow_addresses(world.ids["red"], [bad])
    with pytest.raises(UsersError):
        c.add_token(world.ids["red"], "x", "admin")


def test_disabling_someone_on_the_list_in_env_keeps_them_out(store):
    """With or without tenants: being on EYETABLE_ALLOWED_USERS doesn't undo Disable."""
    signin = SignIn(TOKEN, allowed="ann@x.co")
    signin.directory = Directory(store)
    session = signin.session_for(Person("ann@x.co", "google"))["session"]
    assert signin.check_session(session)
    signin.directory.save_user("ann@x.co", "reader")
    store.set_user_disabled("ann@x.co", True)
    assert signin.check_session(session) is None
