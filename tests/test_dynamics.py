"""Business Central and Dynamics 365 as sources, against a stand-in for Microsoft's servers."""

import datetime as dt
import json
import re
import urllib.parse
from decimal import Decimal

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from eyetable import dynamics, keys
from eyetable.api import create_app
from eyetable.dbconnect import ConnectionError_, prepare
from eyetable.dynamics import DynamicsConnector
from eyetable.engine import Engine
from eyetable.network import Network

TOKEN = "test-token-0123456789"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "the~client~secret"
BC = f"Dynamics=BusinessCentral;Tenant=contoso.com;Environment=Production;Company=CRONUS;ClientId=app-1;ClientSecret={SECRET}"
D365 = f"Dynamics=365;Url=https://contoso.crm.dynamics.com/main.aspx;Tenant=contoso.com;ClientId=app-1;ClientSecret={SECRET}"
ROOT = "/v2.0/contoso.com/Production/api/v2.0"
NS = "Microsoft.NAV"

METADATA = f"""<?xml version="1.0"?><edmx:Edmx Version="4.0" xmlns:edmx="http://docs.oasis-open.org/odata/ns/edmx"><edmx:DataServices>
<Schema Namespace="{NS}" xmlns="http://docs.oasis-open.org/odata/ns/edm">
<EntityType Name="company"><Property Name="id" Type="Edm.Guid"/><NavigationProperty Name="salesInvoices" Type="Collection({NS}.salesInvoice)"/></EntityType>
<EntityType Name="customer"><Property Name="id" Type="Edm.Guid"/><Property Name="displayName" Type="Edm.String"/>
 <Property Name="balance" Type="Edm.Decimal"/><Property Name="blocked" Type="{NS}.customerBlocked"/><Property Name="since" Type="Edm.Date"/>
 <Property Name="picture" Type="Edm.Stream"/><Property Name="lastModifiedDateTime" Type="Edm.DateTimeOffset"/></EntityType>
<EntityType Name="salesInvoice"><Property Name="id" Type="Edm.Guid"/><Property Name="number" Type="Edm.String"/>
 <NavigationProperty Name="salesInvoiceLines" Type="Collection({NS}.salesInvoiceLine)"/></EntityType>
<EntityType Name="salesInvoiceLine"><Property Name="id" Type="Edm.Guid"/><Property Name="documentId" Type="Edm.Guid"/><Property Name="amount" Type="Edm.Decimal"/></EntityType>
<EntityContainer Name="NAV"><EntitySet Name="companies" EntityType="{NS}.company"/><EntitySet Name="customers" EntityType="{NS}.customer"/>
<EntitySet Name="salesInvoices" EntityType="{NS}.salesInvoice"/><EntitySet Name="salesInvoiceLines" EntityType="{NS}.salesInvoiceLine"/></EntityContainer>
</Schema></edmx:DataServices></edmx:Edmx>"""


class Microsoft:
    """Signs the app in, pages (two rows at a time), and answers as each API does."""

    def __init__(self):
        self.asked, self.sign_ins, self.trouble, self.tokens = [], 0, [], 0
        self.companies = [{"id": "c-1", "name": "CRONUS", "displayName": "Cronus Inc"}, {"id": "c-2", "name": "Other"}]
        self.customers = [{"@odata.etag": "x", "id": f"id-{i}", "displayName": f"Customer {i}", "balance": 100 if i == 1 else 10.25,
                           "blocked": "Ship_x0020_Only", "since": "0001-01-01" if i == 1 else "2024-02-03",
                           "lastModifiedDateTime": f"2026-01-0{i}T10:00:00.12{i}Z"} for i in range(1, 6)]
        self.accounts = [{"@odata.etag": "x", "accountid": f"a-{i}", "name": f"Account {i}", "revenue": 5, "statuscode": 1,
                          "statuscode@OData.Community.Display.V1.FormattedValue": "Active", "_ownerid_value": "u-1",
                          "_ownerid_value@OData.Community.Display.V1.FormattedValue": "Ann", "_ownerid_value@Microsoft.Dynamics.CRM.lookuplogicalname": "systemuser",
                          "modifiedon": f"2026-01-0{i}T10:00:00Z"} for i in range(1, 4)]

    def page(self, request, rows):
        q = dict(urllib.parse.parse_qsl(request.url.query.decode()))
        if "$top" in q:
            rows = rows[:int(q["$top"])]
        if "$filter" in q:
            field, op, value = q["$filter"].split(" ")
            rows = [r for r in rows if (r[field] >= value if op == "ge" else r[field] > value)]
        at = int(q.get("at", 0))
        body = {"value": rows[at:at + 2]}
        if at + 2 < len(rows):
            body["@odata.nextLink"] = str(request.url.copy_merge_params({"at": at + 2}))
        return httpx.Response(200, json=body)

    def __call__(self, request):
        url, path = request.url, urllib.parse.unquote(request.url.path)
        if url.host == "login.microsoftonline.com":
            form = dict(urllib.parse.parse_qsl(request.content.decode()))
            self.sign_ins += 1
            self.scope = form["scope"]
            if form["client_secret"] != SECRET:
                return httpx.Response(401, json={"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided."})
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"t{self.tokens}", "expires_in": 3600})
        self.asked.append((request.method, str(url), dict(request.headers)))
        assert request.method == "GET"  # it only ever reads
        if self.trouble:
            return self.trouble.pop(0)
        if request.headers["authorization"] != f"Bearer t{self.tokens}":
            return httpx.Response(401, json={"error": {"message": "expired"}})
        return self.business_central(request, path) if url.host == "api.businesscentral.dynamics.com" else self.dynamics_365(request, path)

    def business_central(self, request, path):
        assert path.startswith(ROOT), path
        path = path[len(ROOT):]
        if path == "/$metadata":
            return httpx.Response(200, text=METADATA)
        if path == "/companies":
            return self.page(request, self.companies)
        path = path.replace("/companies(c-1)", "")
        if path == "/customers/$count":
            return httpx.Response(200, text="\ufeff5")
        if path == "/customers":
            return self.page(request, self.customers)
        if path.startswith("/salesInvoiceLines"):
            return httpx.Response(400, json={"error": {"code": "x", "message": "You must specify an Id or a Document Id to get the lines.  CorrelationId:  abc."}})
        if path == "/salesInvoices":
            if "$expand" in str(request.url) or "%24expand" in str(request.url):
                more = f"https://api.businesscentral.dynamics.com{ROOT}/companies(c-1)/more"
                return httpx.Response(200, json={"value": [
                    {"id": "i-1", "salesInvoiceLines": [{"id": "l-1", "documentId": "i-1", "amount": 200}], "salesInvoiceLines@odata.nextLink": more},
                    {"id": "i-2", "salesInvoiceLines": [{"id": "l-3", "documentId": "i-2", "amount": 7.5}]}]})
            return self.page(request, [{"id": "i-1", "number": "1"}, {"id": "i-2", "number": "2"}])
        if path == "/more":
            return httpx.Response(200, json={"value": [{"id": "l-2", "documentId": "i-1", "amount": 200}]})
        return httpx.Response(404, json={"error": {"message": f"no {path}"}})

    def dynamics_365(self, request, path):
        path = path.removeprefix("/api/data/v9.2")
        if path == "/EntityDefinitions":
            return self.page(request, [{"LogicalName": "account", "EntitySetName": "accounts", "IsIntersect": False},
                                       {"LogicalName": "hidden", "EntitySetName": None, "IsIntersect": False},
                                       {"LogicalName": "pair", "EntitySetName": "pairs", "IsIntersect": True}])
        if path == "/EntityDefinitions(LogicalName='account')":
            return httpx.Response(200, json={"EntitySetName": "accounts"})
        if path == "/EntityDefinitions(LogicalName='account')/Attributes":
            return self.page(request, [{"LogicalName": n, "AttributeType": t, "AttributeOf": of, "IsValidForRead": True} for n, t, of in (
                ("accountid", "Uniqueidentifier", None), ("name", "String", None), ("revenue", "Money", None), ("statuscode", "Status", None),
                ("statuscodename", "Virtual", "statuscode"), ("ownerid", "Owner", None), ("owneridname", "String", "ownerid"),
                ("modifiedon", "DateTime", None), ("entityimage", "Virtual", None))])
        if path == "/accounts":
            return self.page(request, self.accounts)
        return httpx.Response(404, json={"error": {"message": f"no {path}"}})


@pytest.fixture
def ms(monkeypatch):
    fake = Microsoft()
    monkeypatch.setattr(Network, "http_client", lambda self, mounts=None, **o: httpx.Client(transport=httpx.MockTransport(fake), **o))
    monkeypatch.setattr(dynamics.time, "sleep", lambda s: fake.__dict__.setdefault("waited", []).append(s))
    return fake


@pytest.fixture
def engine(store, ms):
    return Engine(store, environ={"EYETABLE_SECRET_KEY": Fernet.generate_key().decode()})


def connect(text, *tables, **more):
    p = prepare(text, Fernet.generate_key().decode())
    schema = "v2.0" if "kind" in p.config["dynamics"] and p.config["dynamics"]["kind"] == dynamics.BC else "dataverse"
    items = [{"key": t, "schema": schema, "table": t, "kind": "table", "name": t} for t in tables]
    return DynamicsConnector({**p.config, "password": SECRET, "label": p.label, "tables": items, **more})


def load(engine, text, *tables):
    schema = "v2.0" if "BusinessCentral" in text else "dataverse"
    out = engine.load_db_objects(text, [{"schema": schema, "name": t, "kind": "table", "source": t.lower()} for t in tables])
    assert all(r["status"] == "succeeded" for r in out), out
    return out


def rows(store, table):
    with store.db.connect() as conn:
        return [dict(r) for r in conn.exec_driver_sql(f'SELECT * FROM {store.qualified(table)} ORDER BY "ET_id"').mappings()]


# -- connecting ---------------------------------------------------------------------------


def test_choosing_from_business_central(store, engine, ms):
    c = TestClient(create_app(engine, TOKEN))
    r = c.post("/api/db/inspect", headers=AUTH, json={"connection": BC}).json()
    assert [o["name"] for o in r["objects"]] == ["customers", "salesInvoiceLines", "salesInvoices"]
    assert r["objects"][0]["suggested_name"] == "cronus_customers" and "Production" in r["label"]
    assert SECRET not in json.dumps(r) and ms.scope == "https://api.businesscentral.dynamics.com/.default"
    assert all(h["data-access-intent"] == "ReadOnly" for _, _, h in ms.asked)  # off its users' database


def test_choosing_from_dynamics_365(store, engine, ms):
    c = TestClient(create_app(engine, TOKEN))
    r = c.post("/api/db/inspect", headers=AUTH, json={"connection": D365}).json()
    assert [(o["name"], o["suggested_name"]) for o in r["objects"]] == [("account", "contoso_account")]
    assert ms.scope == "https://contoso.crm.dynamics.com/.default"
    assert c.post("/api/db/inspect", headers=AUTH, json={"connection": D365, "jump": "corp"}).status_code == 400


@pytest.mark.parametrize("change,says", [
    ((SECRET, "wrong"), "use the secret's Value, not its ID"),
    (("CRONUS", "Nobody"), "the environment has: CRONUS, Other"),
    (("Company=CRONUS;", ""), "add Company="),
    (("Tenant=contoso.com;", ""), "still needs Tenant"),
    (("Tenant=contoso.com", "Tenant=contoso.com/evil"), "Microsoft tenant"),
    (("app-1", "<app ID>"), "fill in ClientId"),
    (("Environment", "Enviroment"), "no setting called enviroment"),
    (("BusinessCentral", "Nav"), "say which"),
    (("Company=CRONUS", "Company=CRONUS;Api=../x"), "publisher/group/version")])
def test_a_connection_that_doesnt_work_says_what_to_fix(store, engine, ms, change, says):
    r = TestClient(create_app(engine, TOKEN)).post("/api/db/inspect", headers=AUTH, json={"connection": BC.replace(*change)})
    assert r.status_code == 400 and says in r.text and SECRET not in r.text, r.text


@pytest.mark.parametrize("url", ["https://evil.com", "https://contoso.crm.dynamics.com.evil.com", "https://evil.com/contoso.crm.dynamics.com",
                                 "https://user@evil.com", "http://127.0.0.1", "contoso.crm.dynamics.com@evil.com"])
def test_the_sign_in_only_goes_to_microsoft(url):
    with pytest.raises(ConnectionError_, match="address, such as"):
        prepare(D365.replace("https://contoso.crm.dynamics.com/main.aspx", url), None)


def test_a_next_page_somewhere_else_isnt_followed(ms):
    with connect(BC, "customers") as conn:
        list(conn.read("customers"))
        ms.trouble = [httpx.Response(200, json={"value": [], "@odata.nextLink": "https://api.businesscentral.dynamics.com.evil.com/x"})]
        with pytest.raises(ConnectionError_, match="another address"):
            list(conn.read("customers"))


def test_the_secret_is_stored_encrypted_and_never_shown(store, engine, ms):
    load(engine, BC, "customers")
    assert SECRET not in json.dumps(store.get_source("customers").config)
    c = TestClient(create_app(engine, TOKEN))
    s = c.get("/api/sources/customers/settings", headers=AUTH).json()
    assert s["format"] == "dynamics" and s["has_password"] and SECRET not in json.dumps(s)
    assert s["connection"].startswith("Dynamics=BusinessCentral;Tenant=contoso.com;Environment=Production;Company=CRONUS;")
    # saved again as shown, it keeps its secret; a new secret is checked before it's kept
    assert c.put("/api/sources/customers/settings", headers=AUTH, json={"connection": s["connection"]}).status_code == 200
    r = c.put("/api/sources/customers/settings", headers=AUTH, json={"password": "wrong"})
    assert r.status_code == 400 and "ClientSecret is wrong" in r.text
    assert engine.reload_source("customers")[0].status == "succeeded"


def test_dynamics_isnt_a_destination(store, engine, ms):
    r = TestClient(create_app(engine, TOKEN)).post("/api/destinations/test", headers=AUTH, json={"connection": BC})
    assert "only be loaded from" in r.text


# -- loading ------------------------------------------------------------------------------


def test_business_central_rows(store, engine, ms):
    load(engine, BC, "customers")
    found = rows(store, "customers__data")
    assert [r["displayname"] for r in found] == [f"Customer {i}" for i in range(1, 6)]  # three pages
    assert found[0]["blocked"] == "Ship Only" and found[0]["since"] is None and str(found[1]["since"]).startswith("2024-02-03")
    assert float(found[0]["balance"]) == 100 and float(found[1]["balance"]) == 10.25
    assert not any("odata" in c for c in found[0]) and "picture" not in found[0]
    assert next(d for _, d in store.list_datasets("customers")).row_count == 5


def test_business_central_incremental(store, engine, ms):
    load(engine, BC, "customers")
    keys.choose_increment(store, "customers__data", "lastmodifieddatetime")
    keys.choose_key(store, "customers__data", ["id"])
    ms.customers[0].update(displayName="Renamed", lastModifiedDateTime="2026-02-01T00:00:00Z")
    ms.customers.append({**ms.customers[1], "id": "id-6", "displayName": "New", "lastModifiedDateTime": "2026-02-02T00:00:00Z"})
    ms.asked.clear()
    result = engine.reload_source("customers", incremental=True)[0]
    assert result.status == "succeeded", result.error
    asked = [urllib.parse.unquote(u) for _, u, _ in ms.asked if "filter" in u]
    assert "lastModifiedDateTime ge 2026-01-05T10:00:00.125Z" in asked[0]  # only the newer rows are asked for
    now = {r["id"]: r["displayname"] for r in rows(store, "customers__data") if r.get("ET_isCurrent") in (None, True, 1)}
    assert len(now) == 6 and now["id-1"] == "Renamed" and now["id-6"] == "New"


def test_document_lines_come_through_their_documents(store, engine, ms):
    load(engine, BC, "salesInvoiceLines")
    assert [(r["id"], float(r["amount"])) for r in rows(store, "salesinvoicelines__data")] == [("l-1", 200), ("l-2", 200), ("l-3", 7.5)]
    with connect(BC, "salesInvoiceLines") as conn:
        assert [r["id"] for r in conn.sample("salesInvoiceLines", 2)] == ["l-1", "l-2"]


def test_dynamics_365_rows_with_labels(store, engine, ms):
    load(engine, D365, "account")
    found = rows(store, "account__data")
    assert len(found) == 3
    r = found[0]
    assert (r["ownerid"], r["owneridname"], r["statuscode"], r["statuscodename"], float(r["revenue"])) == ("u-1", "Ann", 1, "Active", 5)
    assert not any("odata" in c or c.startswith("_") or c == "entityimage" for c in r)
    keys.choose_increment(store, "account__data", "modifiedon")
    ms.accounts.append({**ms.accounts[0], "accountid": "a-9", "modifiedon": "2026-03-01T00:00:00Z"})
    ms.asked.clear()
    assert engine.reload_source("account", incremental=True)[0].rows == 1
    assert any("modifiedon gt 2026-01-03T10:00:00Z" in urllib.parse.unquote(u) for _, u, _ in ms.asked)


# -- when Microsoft is busy ----------------------------------------------------------------


def test_it_waits_as_long_as_its_told(ms):
    with connect(BC, "customers") as conn:
        ms.trouble = [httpx.Response(429, headers={"Retry-After": "17"}), httpx.Response(503)]
        assert sum(len(b) for b in conn.read("customers")) == 5
        assert ms.waited == [17, 4]


def test_a_sign_in_that_ends_early_is_renewed(ms):
    with connect(BC, "customers") as conn:
        batches = conn.read("customers")
        next(batches)
        ms.tokens += 1  # Microsoft forgot ours
        assert sum(len(b) for b in batches) == 3 and ms.sign_ins == 2


def test_it_gives_up_in_the_end_and_says_why(ms):
    with connect(BC, "customers") as conn:
        ms.trouble = [httpx.Response(429, json={"error": {"message": "Too many"}}) for _ in range(dynamics.ATTEMPTS)]
        with pytest.raises(ConnectionError_, match="Too many"):
            list(conn.read("customers"))


def test_not_being_allowed_says_where_to_fix_it(ms):
    for text, table, where in ((BC, "customers", "Microsoft Entra Applications"), (D365, "account", "application user")):
        with connect(text, table) as conn:
            ms.trouble = [httpx.Response(403, json={"error": {"message": "nope"}})]
            with pytest.raises(ConnectionError_, match=where):
                list(conn.read(table))


# -- values --------------------------------------------------------------------------------


@pytest.mark.parametrize("value,kind,as_", [
    (dt.datetime(2026, 1, 2, 3, 4, 5, 120000), "Edm.DateTimeOffset", "2026-01-02T03:04:05.12Z"),
    (dt.datetime(2026, 1, 2, 3, tzinfo=dt.timezone(dt.timedelta(hours=-8))), "DateTime", "2026-01-02T11:00:00Z"),
    (dt.date(2026, 1, 2), "Edm.Date", "2026-01-02"), (dt.date(2026, 1, 2), "Edm.DateTimeOffset", "2026-01-02T00:00:00Z"),
    (Decimal("5.50"), "Edm.Decimal", "5.50"), ("O'Hara", "Edm.String", "'O''Hara'"), ("x' or 1 eq 1", "Edm.Guid", "'x'' or 1 eq 1'")])
def test_values_in_a_filter(value, kind, as_):
    assert dynamics._literal(value, kind) == as_


def test_a_tenants_dynamics_goes_through_the_guard():
    """In a tenant's eyetable it connects as every other source there does (network.py)."""
    from eyetable.connectors import build_connector
    from eyetable.network import Guard, _GuardedBackend

    p = prepare(BC, Fernet.generate_key().decode())
    conn = build_connector("dbtable", {**p.config, "password": SECRET, "tables": []}, Network(guard=Guard()))
    assert isinstance(conn, DynamicsConnector) and isinstance(conn._client._transport._pool._network_backend, _GuardedBackend)
    conn.close()


def test_a_doctype_in_the_list_of_tables_is_refused():
    with pytest.raises(ConnectionError_):
        dynamics._read_metadata(b'<!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>')
