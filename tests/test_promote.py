"""Promoting from one of a customer's tenants to the next (promote.py): what goes, what stays, and who may."""

import json

import pytest

from eyetable import promote
from eyetable.control import TenantPeople
from eyetable.credentials import decrypt_secrets
from eyetable.engine import Engine
from eyetable.users import Directory, UsersError
from test_tenants import KEY, World  # noqa: F401

CURL = "curl 'https://dev.example.com/v1/items?limit=5' -H 'Authorization: Bearer dev-token'"


class Stages(World):
    """Acme, with Dev, Test and Prod; and red and blue, as before."""

    def __init__(self, tmp_path, monkeypatch):
        super().__init__(tmp_path, monkeypatch)
        from cryptography.fernet import Fernet

        for name in ("Dev", "Test", "Prod"):
            t = self.control.add_tenant(name, customer="Acme")
            url = f"sqlite:///{(tmp_path / name).as_posix()}.db"
            self.ids[name] = t["id"]
            self.control.set_logins(t["id"], {"main": url, "reader": url, "limited": url, "author": ""}, Fernet.generate_key().decode())
        self.customer = self.control.find_customer("Acme")["id"]
        self.door.tenants.sync()
        for name in ("Dev", "Test", "Prod"):
            self.stores[name] = self.app(name).state.store
        self.dev, self.test, self.prod = (self.as_("ted@home.co", n) for n in ("Dev", "Test", "Prod"))
        self.ok("PUT", f"/api/admin/customers/{self.customer}/path", self.dev, tenants=[self.ids[n] for n in ("Dev", "Test", "Prod")])

    def app(self, name):
        return self.door.tenants.app(self.ids[name])

    def ok(self, method, path, h, **body):
        r = self.c.request(method, path, headers=h, **({"json": body} if body else {}))
        assert r.status_code < 300, (method, path, r.text)
        return r.json()

    def upload(self, h, name, text, create=True):
        r = self.c.post(f"/api/sources/{name}/uploads", headers=h, data={"create": str(create).lower()}, files={"file": ("f.csv", text.encode())})
        assert r.status_code == 200, r.text

    def give(self, email, **roles):
        self.ok("PUT", f"/api/admin/users/{email}", self.dev, role="reader")
        self.ok("PUT", f"/api/admin/users/{email}/tenants", self.dev, tenants=[{"tenant_id": self.ids[n], "role": r} for n, r in roles.items()])
        return self.as_(email)

    def plan(self, h):
        p = self.ok("GET", "/api/promotion", h)
        return p, {i["id"]: i for i in p["items"]}

    def go(self, h, *ids, **options):
        r = self.ok("POST", "/api/promotion", h, items=list(ids), seen=self.plan(h)[0]["seen"], **options)
        return {x["id"]: x for x in r["results"]}


@pytest.fixture
def w(tmp_path, monkeypatch):
    w = Stages(tmp_path, monkeypatch)
    yield w
    w.door.tenants.stop()


def said(item, level=None):
    return " ".join(i["text"] for i in item["issues"] if level in (None, i["level"]))


def filled(w):
    """Dev has a source with a key, tags, a group on a schedule and a model."""
    w.upload(w.dev, "parts", "id,what,qty\n1,bolt,5\n2,nut,6\n")
    w.ok("PUT", "/api/tables/parts__data/key", w.dev, columns=["id"])
    w.ok("PUT", "/api/sources/parts/tags", w.dev, tags=["stock"])
    w.ok("POST", "/api/groups", w.dev, name="Nightly", members=["parts"], schedule={"type": "daily", "times": ["02:00"], "days": [0, 1, 2, 3, 4, 5, 6], "timezone": "UTC"}, notify="ops@acme.example")
    w.ok("POST", "/api/models", w.dev, name="stock", sql="SELECT * FROM parts")


def test_the_whole_way_to_an_empty_tenant(w):
    filled(w)
    p, items = w.plan(w.dev)
    assert p["to"]["name"] == "Test" and [t["name"] for t in p["path"]] == ["Dev", "Test", "Prod"]
    assert set(items) == {"source:parts", "group:Nightly", "model:stock"} and all(i["new"] and i["ready"] for i in items.values())
    assert "makes the table parts__data, empty, with 3 columns" in items["source:parts"]["changes"]
    assert "don't go along" in said(items["source:parts"], "look")
    assert items["group:Nightly"]["needs"] == items["model:stock"]["needs"] == ["source:parts"]
    assert not w.stores["Test"].list_sources()  # looking changes nothing

    done = w.go(w.dev, *items)
    assert {r["status"] for r in done.values()} == {"done"}, done
    b = w.stores["Test"]
    assert b.count_rows("parts__data") == 0 and b.history_key("parts__data") == ["id"] and b.tags_by_source() == {"parts": ["stock"]}
    group = b.list_groups()[0]
    assert group.members == ["parts"] and group.enabled and group.next_run_at and group.notify and group.schedule["times"] == ["02:00"]
    assert b.get_model("stock").sql == "SELECT * FROM parts" and not b.get_model("stock").api_enabled
    # its first load there works, and keeps history
    w.upload(w.test, "parts", "id,what,qty\n1,bolt,9\n", create=False)
    assert "bolt" in w.c.post("/api/query", headers=w.test, json={"sql": "SELECT * FROM parts"}).text
    _, items = w.plan(w.dev)
    assert {i["state"] for i in items.values()} == {"same"}
    # and it's in the log of both, and on the list of what was promoted
    assert "Promoted to the next tenant" in str(w.stores["Dev"].list_audit()) and "Promoted from Acme \u00b7 Dev: source parts" in str(b.list_audit())
    past = w.plan(w.dev)[0]["past"]
    assert past[0]["by"] == "ted@home.co" and past[0]["report"]["to"] == "Acme \u00b7 Test"


def test_data_and_history_there_stay(w):
    filled(w)
    w.go(w.dev, "source:parts")
    w.upload(w.test, "parts", "id,what,qty\n1,bolt,9\n", create=False)
    w.upload(w.test, "parts", "id,what,qty\n1,bolt,10\n", create=False)
    b = w.stores["Test"]
    before = [tuple(r)[:4] for r in b.db.connect().exec_driver_sql("SELECT ET_id, id, what, qty FROM parts__data ORDER BY 1")]
    assert len(before) == 2  # two versions
    w.upload(w.dev, "parts", "id,what,qty,color\n1,bolt,5.5,red\n", create=False)
    _, items = w.plan(w.dev)
    assert items["source:parts"]["state"] == "changed" and any("color (text)" in c for c in items["source:parts"]["changes"])
    assert w.go(w.dev, "source:parts")["source:parts"]["status"] == "done"
    assert [tuple(r)[:4] for r in b.db.connect().exec_driver_sql("SELECT ET_id, id, what, qty FROM parts__data ORDER BY 1")] == before
    assert "color" in {c["name"] for c in b.columns("parts__data")} and b.history_key("parts__data") == ["id"]


def test_what_differs_there_is_kept_and_pointed_out(w):
    filled(w)
    w.upload(w.test, "parts", "id,what,qty,extra\n1,bolt,many,x\n")
    w.ok("PUT", "/api/tables/parts__data/key", w.test, columns=["what"])
    w.ok("PUT", "/api/sources/parts/tags", w.test, tags=["own"])
    _, items = w.plan(w.dev)
    text = said(items["source:parts"])
    assert "matched by what in Test and by id in Dev" in text and "has extra in Test and not in Dev" in text and "#stock will see it" in text
    w.go(w.dev, "source:parts")
    b = w.stores["Test"]
    assert b.history_key("parts__data") == ["what"] and b.tags_by_source()["parts"] == ["own", "stock"]
    assert {c["name"] for c in b.columns("parts__data")} >= {"extra"} and b.count_rows("parts__data") == 1


def test_a_key_that_doesnt_hold_there(w):
    filled(w)
    w.upload(w.test, "parts", "id,what,qty\n1,bolt,1\n1,nut,2\n")
    r = w.go(w.dev, "source:parts")["source:parts"]
    assert r["status"] == "done" and "didn't get the natural key id" in said(r)
    assert not w.stores["Test"].has_history("parts__data") and w.stores["Test"].count_rows("parts__data") == 2


def test_another_table_by_the_same_name_is_never_replaced(w):
    filled(w)
    w.upload(w.test, "bits", "id\n7\n")
    w.ok("PUT", "/api/sources/bits/naming", w.test, table="bits__data", new_table="parts__data")
    w.upload(w.test, "bits", "id\n7\n", create=False)
    _, items = w.plan(w.dev)
    assert not items["source:parts"]["ready"] and "already has a table named parts__data" in said(items["source:parts"], "stop")
    r = w.go(w.dev, "source:parts", "group:Nightly")
    assert r["source:parts"]["status"] == r["group:Nightly"]["status"] == "failed"
    assert w.stores["Test"].count_rows("parts__data") == 1 and not w.stores["Test"].source_exists("parts") and not w.stores["Test"].list_groups()


def test_api_sources_keep_each_stages_address_and_key(w):
    e = w.app("Dev").state.engine
    from eyetable import curl

    _, config, _ = curl.prepare(CURL, e.secret_key)
    e.store.save_source("items", "curl", {**config, "pagination": {"request": {"type": "page"}}})
    _, items = w.plan(w.dev)
    assert not items["source:items"]["ready"] and "no password or key" in said(items["source:items"], "stop")
    assert items["source:items"]["secrets"] == ["the Authorization header"]
    assert w.go(w.dev, "source:items")["source:items"]["status"] == "failed" and not w.stores["Test"].source_exists("items")

    put = lambda t, **b: w.c.put("/api/promotion/places/items", headers=w.dev, json={"tenant_id": w.ids[t], "test": False, **b})  # noqa: E731
    assert put("Test", address="https://test.example.com").status_code == 200  # its key is still missing
    assert "no value for the Authorization header" in said(w.plan(w.dev)[1]["source:items"], "stop")
    assert put("Test", address="https://test.example.com", secrets={"the Authorization header": "test-token"}).status_code == 200
    assert put("Prod", address="https://prod.example.com", secrets={"the Authorization header": "prod-token"}).status_code == 200
    assert not w.stores["Test"].source_exists("items")
    assert w.go(w.dev, "source:items")["source:items"]["status"] == "done"
    assert w.go(w.test, "source:items")["source:items"]["status"] == "done"
    for name, token in (("Test", "test-token"), ("Prod", "prod-token")):
        s = w.stores[name].get_source("items")
        assert curl.stored_request(s.config)["url"] == f"https://{name.lower()}.example.com/v1/items?limit=5" and s.config["pagination"]
        assert decrypt_secrets(s.config["variables"]["secret_1"], w.app(name).state.engine.secret_key) == f"Bearer {token}"

    # a changed request goes along; the address and key stay
    _, config, _ = curl.prepare(CURL.replace("limit=5", "limit=50").replace("-H", "-H 'X-New: 1' -H"), e.secret_key)
    e.store.save_source("items", "curl", config)
    assert "its request" in w.plan(w.dev)[1]["source:items"]["changes"]
    w.go(w.dev, "source:items")
    s = w.stores["Test"].get_source("items")
    assert curl.stored_request(s.config)["url"] == "https://test.example.com/v1/items?limit=50" and "dev-token" not in json.dumps(decrypt_secrets(s.config, w.app("Test").state.engine.secret_key))
    # a key it didn't need before is asked for, and kept until the request that uses it gets there
    _, config, _ = curl.prepare(CURL.replace("-H", "-H 'X-Api-Key: dev-two' -H"), e.secret_key)
    e.store.save_source("items", "curl", config)
    assert "no value for the X-Api-Key header" in said(w.plan(w.dev)[1]["source:items"], "stop")
    assert put("Test", secrets={"the X-Api-Key header": "test-two"}).status_code == 200 and w.stores["Test"].get_source("items").config == s.config
    w.go(w.dev, "source:items")
    s = decrypt_secrets(w.stores["Test"].get_source("items").config, w.app("Test").state.engine.secret_key)
    assert sorted(s["variables"].values()) == ["Bearer test-token", "test-two"]
    grid = w.ok("GET", "/api/promotion/places", w.dev)["sources"]
    assert [grid[0]["stages"][str(w.ids[n])]["reads"] for n in ("Dev", "Test", "Prod")] == [f"{n}.example.com" for n in ("dev", "test", "prod")]


def test_a_stage_with_a_whole_request_of_its_own(w):
    from eyetable import curl

    e = w.app("Dev").state.engine
    e.store.save_source("items", "curl", curl.prepare(CURL, e.secret_key)[1])
    w.ok("PUT", "/api/promotion/places/items", w.dev, tenant_id=w.ids["Test"], test=False,
         command="curl 'https://test.example.com/other?company=9' -H 'X-Key: k'")
    e.store.save_source("items", "curl", {**curl.prepare(CURL, e.secret_key)[1], "records_path": {"request": "rows"}})
    r = w.go(w.dev, "source:items")["source:items"]
    s = w.stores["Test"].get_source("items")
    assert "whole request of its own" in said(r) and "company=9" in curl.stored_request(s.config)["url"] and s.config["records_path"]


def test_the_very_same_connection_only_when_asked_for(w):
    from eyetable import curl

    e = w.app("Dev").state.engine
    e.store.save_source("items", "curl", curl.prepare(CURL, e.secret_key)[1])
    r = w.ok("PUT", "/api/promotion/places/items", w.dev, tenant_id=w.ids["Test"], same=True, test=False)
    assert "dev-token" not in json.dumps(r) and w.go(w.dev, "source:items")["source:items"]["status"] == "done"
    s = w.stores["Test"].get_source("items")
    assert s.config["variables"] != e.store.get_source("items").config["variables"]  # with the tenant's own encryption key
    assert decrypt_secrets(s.config["variables"]["secret_1"], w.app("Test").state.engine.secret_key) == "Bearer dev-token"


def test_a_saved_secret_of_the_same_name_is_used(w):
    from eyetable import curl, saved

    e = w.app("Dev").state.engine
    config = curl.prepare(CURL, e.secret_key)[1]
    w.ok("POST", "/api/saved-secrets", w.dev, name="items_key", value="dev-token")
    e.store.save_source("items", "curl", saved.put(config, "secret_1", saved.ref("items_key", "Bearer ")))
    assert not w.plan(w.dev)[1]["source:items"]["ready"]
    w.ok("POST", "/api/saved-secrets", w.test, name="items_key", value="test-token")
    item = w.plan(w.dev)[1]["source:items"]
    assert item["ready"] and "the same place as Dev" in said(item, "look")
    w.go(w.dev, "source:items")
    opened = saved.open_config(w.stores["Test"], w.stores["Test"].get_source("items").config, w.app("Test").state.engine.secret_key)
    assert opened["variables"]["secret_1"] == "Bearer test-token"


def test_a_server_setting_cant_be_carried_to_a_tenant(w, monkeypatch):
    s = w.stores["Dev"]
    s.save_source("db", "dbtable", {"url": "postgresql+psycopg://u@db.example.com/x", "password": "${ERP_PASSWORD}", "schema": "dbo", "table": "t", "kind": "table", "label": "x"})
    assert "a setting of the server" in said(w.plan(w.dev)[1]["source:db"], "stop")
    for given in ({"same": True}, {"password": "${ERP_PASSWORD}"}):
        r = w.c.put("/api/promotion/places/db", headers=w.dev, json={"tenant_id": w.ids["Test"], "test": False, **given})
        assert r.status_code == 400 and "setting" in r.text


def test_database_sources(w, monkeypatch):
    """Each stage its own database and schema; a table added in dev goes along, one only there stays."""
    dev, test = w.stores["Dev"], w.stores["Test"]
    monkeypatch.setattr(Engine, "discover", lambda self, name: [])
    key = w.app("Dev").state.engine.secret_key
    from eyetable.credentials import encrypt_secret

    item = lambda n, schema="dbo": {"key": f"{schema}.{n}", "schema": schema, "table": n, "kind": "table", "name": n}  # noqa: E731
    source = lambda *t: {"url": "postgresql+psycopg://u@dev-db.example.com/x", "label": "dev-db / x", "password": encrypt_secret("dev-pw", key), "schema": "dbo",  # noqa: E731
                         "table": t[0]["table"], "kind": "table", "tables": list(t)}
    dev.save_source("erp", "dbtable", source(item("orders")))
    w.ok("PUT", "/api/promotion/places/erp", w.dev, tenant_id=w.ids["Test"], test=False, schema="erp",
         connection="postgresql://u:test-pw@test-db.example.com/x")
    assert w.go(w.dev, "source:erp")["source:erp"]["status"] == "done"
    c = test.get_source("erp").config
    assert "test-db" in c["url"] and c["tables"][0]["schema"] == "erp" and "place_schema" not in c
    assert decrypt_secrets(c["password"], w.app("Test").state.engine.secret_key) == "test-pw"

    test.save_source("erp", "dbtable", {**c, "tables": [*c["tables"], item("local", "erp")]})
    dev.save_source("erp", "dbtable", source(item("orders"), item("lines")))
    found = w.plan(w.dev)[1]["source:erp"]
    assert found["changes"] == ["starts loading erp.lines"] and "also loads erp.local" in said(found)
    w.go(w.dev, "source:erp")
    c = test.get_source("erp").config
    assert [i["table"] for i in c["tables"]] == ["orders", "lines", "local"] and "test-db" in c["url"]
    # pointing it elsewhere later changes only that
    w.ok("PUT", "/api/promotion/places/erp", w.dev, tenant_id=w.ids["Test"], test=False, connection="postgresql://u@new-db.example.com/x")
    c2 = test.get_source("erp").config
    assert "new-db" in c2["url"] and c2["tables"] == c["tables"] and c2["password"] == c["password"]


def test_a_place_that_cant_be_read_changes_nothing(w):
    dev = w.stores["Dev"]
    dev.save_source("erp", "dbtable", {"url": "postgresql+psycopg://u@dev-db.example.com/x", "label": "d", "schema": "dbo", "table": "t", "kind": "table"})
    r = w.c.put("/api/promotion/places/erp", headers=w.dev, json={"tenant_id": w.ids["Test"], "connection": "postgresql://u:p@127.0.0.1/x"})
    assert r.status_code == 400 and "can't be read there, so nothing was changed" in r.text
    assert w.stores["Test"].get_place("erp") is None


def test_a_folder_for_each_stage(w, tmp_path):
    folders = {n: tmp_path / f"{n}-files" for n in ("Dev", "Test", "secret")}
    for n, f in folders.items():
        f.mkdir()
        (f / "stock_1.csv").write_text(f"id,what\n1,{n}\n")
    (folders["Test"] / "stock_2.csv").symlink_to(folders["secret"] / "stock_1.csv")
    set_ = lambda t, n: w.ok("PUT", f"/api/admin/tenants/{w.ids[t]}", w.dev, folders=[str(folders[n])])  # noqa: E731
    set_("Dev", "Dev")
    w.stores["Dev"].save_source("stock", "file", {})
    w.ok("PUT", "/api/sources/stock/settings", w.dev, folder=str(folders["Dev"]), pattern="stock_*.csv")
    w.ok("POST", "/api/sources/stock/reload", w.dev, x=1)
    assert "can't read Dev's folder" in said(w.plan(w.dev)[1]["source:stock"], "stop")
    put = lambda f: w.c.put("/api/promotion/places/stock", headers=w.dev, json={"tenant_id": w.ids["Test"], "folder": str(f)})  # noqa: E731
    assert put(folders["Test"]).status_code == 400  # no folder of the server's is a tenant's until a super admin says so
    set_("Test", "Test")
    assert put(folders["Test"]).status_code == 200 and put(folders["secret"]).status_code == 400 and put(folders["Test"] / "..").status_code == 400
    r = w.go(w.dev, "source:stock", load=True)["source:stock"]
    assert r["status"] == "done"
    queue = w.app("Test").state.load_queue
    queue.wait(queue.list()[0]["id"], 20)
    rows = w.c.post("/api/query", headers=w.test, json={"sql": "SELECT what FROM stock"}).text
    assert "Test" in rows and "Dev" not in rows and "secret" not in rows
    r = w.c.put(f"/api/admin/tenants/{w.ids['Test']}", headers=w.dev, json={"folders": ["data"]})
    assert r.status_code == 400


def test_sheets(w):
    sheet = lambda i: f"https://docs.google.com/spreadsheets/d/{i * 30}/edit"  # noqa: E731
    w.stores["Dev"].save_source("plan", "gsheet", {"spreadsheet_id": "a" * 30, "published": False, "url": sheet("a"), "file_title": "Plan", "tab_title": "T"})
    assert "the same place as Dev" in said(w.plan(w.dev)[1]["source:plan"], "look")
    w.ok("PUT", "/api/promotion/places/plan", w.dev, tenant_id=w.ids["Test"], url=sheet("b"), tab="Live")
    w.go(w.dev, "source:plan")
    assert w.stores["Test"].get_source("plan").config == {"spreadsheet_id": "b" * 30, "published": False, "url": sheet("b"), "file_title": sheet("b"), "tab_title": "Live"}


def test_groups_and_models(w):
    filled(w)
    w.upload(w.dev, "bits", "id\n1\n")
    w.ok("POST", "/api/groups", w.dev, name="Both", members=["parts", "bits"], schedule={"type": "daily", "times": ["02:00"], "days": [0, 1, 2, 3, 4, 5, 6], "timezone": "UTC"})
    r = w.go(w.dev, "source:parts", "group:Both", schedules=False)["group:Both"]
    group = next(g for g in w.stores["Test"].list_groups() if g.name == "Both")
    assert "doesn't load bits" in said(r) and group.members == ["parts"] and not group.enabled and group.schedule
    # switched on there, it stays on; its members and times follow
    w.ok("PUT", f"/api/groups/{group.id}", w.test, name="Both", members=["parts"], schedule=group.schedule, enabled=True)
    w.go(w.dev, "source:bits", "group:Both", schedules=False)
    group = w.stores["Test"].get_group(group.id)
    assert group.members == ["parts", "bits"] and group.enabled and group.next_run_at
    # a model that wouldn't run there isn't put there, and the one that was stays
    w.go(w.dev, "model:stock")
    w.ok("POST", "/api/models", w.dev, name="stock", sql="SELECT id FROM parts", replace=True)
    w.upload(w.dev, "more", "id\n1\n")
    w.ok("POST", "/api/models", w.dev, name="extra", sql="SELECT * FROM more")
    r = w.go(w.dev, "model:stock", "model:extra")
    assert r["model:stock"]["status"] == "done" and r["model:extra"]["status"] == "failed"
    assert w.stores["Test"].get_model("stock").sql == "SELECT id FROM parts" and w.stores["Test"].get_model("extra") is None


def test_row_limits_are_never_loosened(w):
    filled(w)
    w.ok("PUT", "/api/models/stock/limits", w.dev, fields=["parts_what"])
    r = w.go(w.dev, "source:parts", "model:stock")["model:stock"]
    assert "limits rows by parts_what" in said(r) and w.stores["Test"].get_model("stock").limit_by == ["parts_what"]
    w.ok("PUT", "/api/models/stock/limits", w.dev, fields=[])
    w.ok("POST", "/api/models", w.dev, name="stock", sql="SELECT id, what FROM parts", replace=True)
    w.go(w.dev, "model:stock")
    assert w.stores["Test"].get_model("stock").limit_by == ["parts_what"]


def test_only_what_was_looked_at_goes(w):
    filled(w)
    seen = w.plan(w.dev)[0]["seen"]
    w.ok("POST", "/api/models", w.dev, name="stock", sql="SELECT id FROM parts", replace=True)
    r = w.c.post("/api/promotion", headers=w.dev, json={"items": ["model:stock"], "seen": seen})
    assert r.status_code == 409 and "changed since" in r.text and not w.stores["Test"].list_models()
    for items in (["source:nope"], ["x"]):
        assert w.c.post("/api/promotion", headers=w.dev, json={"items": items, "seen": w.plan(w.dev)[0]["seen"]}).status_code == 400


def test_who_may_promote_and_what_they_learn(w):
    filled(w)
    w.upload(w.test, "hush", "id\n1\n")
    calls = [("GET", "/api/promotion", None), ("GET", "/api/promotion/places", None), ("POST", "/api/promotion", {"items": ["source:parts"], "seen": "x"}),
             ("PUT", "/api/promotion/places/parts", {"tenant_id": w.ids["Test"], "uploads": True})]
    for email, roles in (("dev@acme.example", {"Dev": "power"}), ("both@acme.example", {"Dev": "power", "Test": "operator"}), ("low@acme.example", {"Dev": "operator", "Test": "power"}),
                         ("skip@acme.example", {"Dev": "power", "Prod": "power"})):
        h = {**w.give(email, **roles), "X-Eyetable-Tenant": str(w.ids["Dev"])}
        assert w.ok("GET", "/api/session", h)["promotes_to"] is None
        for method, path, body in calls:
            r = w.c.request(method, path, headers=h, json=body)
            assert r.status_code in (403, 409) and "Test" not in r.text and "hush" not in r.text, (email, path, r.text)
    token = w.control.add_token(w.ids["Dev"], "t", "power")
    assert w.c.get("/api/promotion", headers={"Authorization": f"Bearer {token}"}).status_code == 409
    assert w.c.get("/api/promotion", headers=w.as_("power@red.co")).status_code == 409  # on no path

    h = {**w.give("lead@acme.example", Dev="power", Test="power"), "X-Eyetable-Tenant": str(w.ids["Dev"])}
    assert w.ok("GET", "/api/session", h)["promotes_to"]["name"] == "Test"
    p, _ = w.plan(h)
    assert [t["name"] for t in p["path"]] == ["Dev", "Test"] and "Prod" not in json.dumps(p)  # which they haven't been given
    assert w.c.put("/api/promotion/places/parts", headers=h, json={"tenant_id": w.ids["Prod"], "uploads": True}).status_code == 404
    assert w.go(h, "source:parts")["source:parts"]["status"] == "done"
    # never backwards, and not from the last stage
    assert w.c.get("/api/promotion", headers={**h, "X-Eyetable-Tenant": str(w.ids["Test"])}).status_code == 409
    assert w.c.get("/api/promotion", headers=w.prod).status_code == 409
    assert w.c.put("/api/promotion/places/parts", headers=w.test, json={"tenant_id": w.ids["Dev"], "uploads": True}).status_code == 404
    assert w.c.put(f"/api/admin/customers/{w.customer}/path", headers=h, json={"tenants": []}).status_code == 403


def test_the_path(w):
    c, ids = w.control, w.ids
    dev, test, prod = ids["Dev"], ids["Test"], ids["Prod"]
    for wrong in ([dev, dev], [dev, ids["red"]], [dev]):
        with pytest.raises(UsersError):
            c.set_path(w.customer, wrong)
    assert [t["id"] for t in c.path_of(prod)] == [dev, test, prod]
    c.set_path(w.customer, [test, prod])
    assert c.path_of(dev) == [] and [t["id"] for t in c.path_of(prod)] == [test, prod]
    c.set_path(w.customer, [dev, test, prod])
    c.give_to_customer(test, "Somebody Else")  # its path isn't theirs
    assert c.path_of(dev) == c.path_of(prod) == c.path_of(test) == []
    assert w.c.get("/api/promotion", headers=w.dev).status_code == 409


def test_a_paused_stage_and_one_thats_busy(w, monkeypatch):
    filled(w)
    w.ok("PUT", f"/api/admin/tenants/{w.ids['Test']}", w.dev, paused=True)
    r = w.c.get("/api/promotion", headers=w.dev)
    assert r.status_code == 409 and "isn't running" in r.text
    w.ok("PUT", f"/api/admin/tenants/{w.ids['Test']}", w.dev, paused=False)
    monkeypatch.setattr(promote.Side, "loading", lambda self, name: True)
    assert "loading in Test right now" in said(w.go(w.dev, "source:parts")["source:parts"])


def test_an_older_directory_gets_the_new_columns(tmp_path):
    from eyetable.control import Control

    url = f"sqlite:///{(tmp_path / 'c').as_posix()}.db"
    c = Control(url, KEY)
    c.init()
    with c.db.begin() as conn:
        for name in ("folders", "next_id"):
            conn.exec_driver_sql(f"ALTER TABLE tenants DROP COLUMN {name}")
    c = Control(url, KEY)
    c.init()
    a = c.add_tenant("A", customer="X")["id"]
    b = c.add_tenant("B", customer="X")["id"]
    assert len(c.set_path(c.find_customer("X")["id"], [a, b])) == 2 and c.tenant(a)["folders"] == []
