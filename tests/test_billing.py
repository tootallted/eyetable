"""What each tenant is billed, and cancelling with notice (billing.py)."""

import datetime as dt

import pytest

from eyetable import billing
from test_tenants import MASTER, world  # noqa: F401  (a fixture)


@pytest.fixture
def day(monkeypatch):
    """Today, which the test can move."""
    class Day:
        now = dt.date(2027, 1, 10)
    monkeypatch.setattr(billing, "today", lambda: Day.now)
    return Day


def recount(w):
    w.door.tenants._counted.clear()
    w.door.tenants.sync()


def bill(w, name="red", who=None):
    r = w.c.get("/api/billing", headers=who or w.as_(f"power@{name}.co"))
    assert r.status_code == 200, r.text
    return r.json()


def of(w, name):
    """The customer whose tenant this is."""
    return w.control.tenant(w.ids[name])["customer_id"]


def listed(w):
    return {c["name"]: c["billing"] for c in w.c.get("/api/admin/tenants", headers=w.as_("ted@home.co")).json()["customers"]}


def connect(w, name, *systems):
    """Sources in a tenant's store, from these systems: (source name, type, config)."""
    for source, type_, config in systems:
        w.stores[name].save_source(source, type_, config)


def database(source, label):
    return source, "dbtable", {"label": label, "schema": "s", "table": source}


def test_the_sums():
    plan = dict(billing.DEFAULTS)
    assert [billing.total_cents(plan, n) for n in (0, 3, 4, 7)] == [250_000, 250_000, 260_000, 290_000]
    assert billing.money(250_000) == "$2,500" and billing.money(9_950) == "$99.50"
    assert billing.plan_said(plan) == "$2,500 a month with 3 sources included, $100 a month for each one more, and 30 days notice to cancel"


def test_a_source_is_a_system_not_a_table(day, world):  # noqa: F811
    w = world
    got = bill(w)
    assert got["systems"] == ["Uploaded files"] and got["months"][0]["total"] == 2500 and (got["base"], got["included"], got["extra"]) == (2500, 3, 100)
    connect(w, "red", database("a", "erp"), database("b", "erp"), database("c", "crm"), ("up2", "file", {}),
            ("s1", "gsheet", {"spreadsheet_id": "1"}), ("s2", "gsheet", {"spreadsheet_id": "2"}), ("x1", "gsheet", {"spreadsheet_id": "3", "provider": "microsoft"}))
    got = bill(w)
    assert got["systems"] == ["crm", "erp", "Excel online", "Google Sheets", "Uploaded files"]
    assert got["months"] == [{"month": "2027-01", "sources": 5, "included": 3, "over": 2, "base": 2500, "extra": 100, "total": 2700}]
    assert bill(w, "blue")["months"][0]["sources"] == 1  # blue's own


def test_a_month_keeps_its_most_and_its_prices(day, world):  # noqa: F811
    w = world
    connect(w, "red", *(database(f"d{i}", f"db{i}") for i in range(4)))
    recount(w)
    for i in range(4):
        w.stores["red"].remove_source(f"d{i}")
    recount(w)
    assert bill(w)["months"][0]["sources"] == 5 and bill(w)["systems"] == ["Uploaded files"]
    day.now = dt.date(2027, 2, 1)
    recount(w)
    r = w.c.put(f"/api/admin/customers/{of(w, 'red')}/billing", headers=w.as_("ted@home.co"), json={"base": 2000, "included": 5, "extra": "49.50"})
    assert r.status_code == 200 and r.json()["billing"]["said"].startswith("$2,000 a month with 5 sources included, $49.50")
    feb, jan = bill(w)["months"]
    assert (jan["month"], jan["total"], jan["base"]) == ("2027-01", 2700, 2500)  # over: as it was
    assert (feb["month"], feb["total"], feb["sources"]) == ("2027-02", 2000, 1)
    connect(w, "red", *(database(f"e{i}", f"db{i}") for i in range(6)))
    assert bill(w)["months"][0]["total"] == 2000 + 2 * 49.5
    assert bill(w, "blue")["base"] == 2500  # one customer's deal is theirs


def test_only_a_super_admin_changes_the_figures(day, world):  # noqa: F811
    w = world
    at = f"/api/admin/customers/{of(w, 'red')}/billing"
    for who in ("power@red.co", "power@home.co", "reader@red.co"):
        assert w.c.put(at, headers=w.as_(who), json={"base": 1}).status_code == 403
    boss = w.as_("ted@home.co")
    for bad in ({"base": -1}, {"included": -1}, {"extra": "1.005"}, {"notice_days": 9999}):
        assert w.c.put(at, headers=boss, json=bad).status_code == 422
    assert w.c.put(at, headers=boss, json={"notice_days": 60}).json()["billing"]["base"] == 2500  # the rest stays
    assert w.c.put(f"/api/admin/customers/{of(w, 'home')}/billing", headers=boss, json={"base": 1}).status_code == 409
    bills = listed(w)
    assert bills["Home Co"] is None and bills["Red Co"]["notice_days"] == 60 and bills["Blue Co"]["notice_days"] == 30


def test_who_sees_the_bill(day, world):  # noqa: F811
    w = world
    for who in ("operator@red.co", "reader@red.co"):
        assert w.c.get("/api/billing", headers=w.as_(who)).status_code == 403
    assert w.c.get("/api/billing", headers=w.as_("power@home.co")).status_code == 409
    assert bill(w)["yours"] is True
    assert bill(w, who=w.as_("ted@home.co", "red"))["yours"] is False


def test_the_customer_cancels_and_it_ends_after_the_notice(day, world):  # noqa: F811
    w = world
    sent = []
    w.door.tenants.app(w.ids["red"]).state.group_runner.mailer = type("M", (), {"send": lambda self, to, *m: sent.append((to, *m))})()
    power, boss = w.as_("power@red.co"), w.as_("ted@home.co", "red")
    token = w.c.post("/api/admin/tokens", headers=boss, json={"name": "job", "role": "power"}).json()["token"]
    for h in (boss, {**MASTER, "X-Eyetable-Tenant": str(w.ids["red"])}, {"Authorization": f"Bearer {token}"}, w.as_("operator@red.co"), w.as_("reader@red.co")):
        assert w.c.post("/api/billing/cancel", headers=h).status_code == 403  # they do it themselves
    assert w.c.post("/api/billing/cancel", headers=power).json() == {"last_day": "2027-02-09"}
    assert sent[0][0] == ["ted@home.co"] and "Red Co" in sent[0][1] and "February 9, 2027" in sent[0][2]
    assert w.c.post("/api/billing/cancel", headers=power).status_code == 409
    assert w.c.put(f"/api/admin/customers/{of(w, 'red')}/billing", headers=boss, json={"notice_days": 5}).status_code == 200
    assert bill(w)["cancelled"]["last_day"] == "2027-02-09" and bill(w)["cancelled"]["by"] == "power@red.co"  # the notice they were given
    assert w.c.post("/api/billing/keep", headers=power).status_code == 200 and bill(w)["cancelled"] is None and len(sent) == 2
    assert w.c.post("/api/billing/cancel", headers=power).json() == {"last_day": "2027-01-15"}

    day.now = dt.date(2027, 1, 15)
    w.door.tenants.sync()
    assert w.c.get("/api/sources", headers=power).status_code == 200  # its last day still works
    day.now = dt.date(2027, 1, 16)
    w.door.tenants.sync()
    assert w.c.get("/api/sources", headers=power).status_code == 403
    assert w.c.get("/api/sources", headers=w.as_("power@blue.co")).status_code == 200
    day.now = dt.date(2027, 2, 2)
    recount(w)
    shown = next(t for t in w.c.get("/api/admin/tenants", headers=w.as_("ted@home.co")).json()["tenants"] if t["name"] == "Red Co")
    assert shown["status"] == "paused" and [m["month"] for m in listed(w)["Red Co"]["months"]] == ["2027-01"]  # not billed since
    # they come back: a super admin resumes it, with everything there and no cancellation left to end it again
    r = w.c.put(f"/api/admin/tenants/{w.ids['red']}", headers=w.as_("ted@home.co"), json={"paused": False})
    assert r.json()["status"] == "active" and listed(w)["Red Co"]["cancelled"] is None
    w.door.tenants.sync()
    assert "red-secret" in w.c.post("/api/query", headers=power, json={"sql": "SELECT * FROM ledger"}).text


def test_a_customer_with_two_tenants_has_one_bill(day, world):  # noqa: F811
    w = world
    boss = w.as_("ted@home.co")
    for tenant, name in (("red", "Prod"), ("blue", "Dev")):
        assert w.c.put(f"/api/admin/tenants/{w.ids[tenant]}", headers=boss, json={"name": name, "customer": "Red Co"}).status_code == 200
    connect(w, "red", database("a", "erp"), database("b", "crm"))
    connect(w, "blue", database("a", "erp"), database("b", "erp-dev"))
    give = lambda **roles: w.control.assign("power@red.co", {w.ids[n]: r for n, r in roles.items()})  # noqa: E731
    # it names what's connected in both, so it's for someone who runs both
    for roles in ({"red": "power"}, {"red": "power", "blue": "operator"}):
        give(**roles)
        for method, path in (("GET", "/api/billing"), ("POST", "/api/billing/cancel"), ("POST", "/api/billing/keep")):
            assert w.c.request(method, path, headers=w.as_("power@red.co", "red")).status_code == 403
        assert w.c.get("/api/session", headers=w.as_("power@red.co", "red")).json()["bill"] is False
    token = {"Authorization": f"Bearer {w.control.add_token(w.ids['red'], 'job', 'power')}"}
    assert w.c.get("/api/billing", headers=token).status_code == 403
    give(red="power", blue="power")
    assert w.c.get("/api/session", headers=w.as_("power@red.co", "red")).json()["bill"] is True
    for tenant in ("red", "blue"):
        got = bill(w, who=w.as_("power@red.co", tenant))
        assert got["name"] == "Red Co" and got["systems"] == ["crm", "erp", "erp-dev", "Uploaded files"]  # one they share counts once
        assert got["months"][0]["total"] == 2600
    # cancelling ends both
    last = w.c.post("/api/billing/cancel", headers=w.as_("power@red.co", "red")).json()["last_day"]
    assert bill(w, who=w.as_("power@red.co", "blue"))["cancelled"]["last_day"] == last
    day.now = dt.date.fromisoformat(last) + dt.timedelta(days=1)
    w.door.tenants.sync()
    assert {t["label"]: t["status"] for t in w.control.list_tenants()} == {"Home Co": "active", "Red Co \u00b7 Dev": "paused", "Red Co \u00b7 Prod": "paused"}


def test_one_customers_figures_are_not_in_anothers_log(day, world):  # noqa: F811
    """A super admin looking at blue changes red: blue's power users read blue's log."""
    w = world
    r = w.c.put(f"/api/admin/customers/{of(w, 'red')}/billing", headers=w.as_("ted@home.co", "blue"), json={"base": 1234})
    assert r.status_code == 200
    assert w.c.put(f"/api/admin/tenants/{w.ids['red']}", headers=w.as_("ted@home.co", "blue"), json={"name": "Crimson"}).status_code == 200
    for text, where in (("1234", "home"), ("Crimson", "home")):
        for name in w.ids:
            assert (text in w.c.get("/api/audit", headers=w.as_(f"power@{name}.co")).text) == (name == where), (text, name)
    w.c.post("/api/billing/cancel", headers=w.as_("power@red.co"))
    assert "Cancelled the account" in w.c.get("/api/audit", headers=w.as_("power@red.co")).text
