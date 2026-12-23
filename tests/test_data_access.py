"""Reading the data from elsewhere: the OData feed for Power BI (odata.py) and the MCP server (mcp.py)."""

import base64
import json
import xml.etree.ElementTree as ET

import pytest
from sqlglot import exp

from eyetable import exports, odata
from test_cubes import AUTH, here  # noqa: F401  (a fixture)


def key_for(here, headers, name="Power BI"):  # noqa: F811
    return here.post("/api/data-keys", headers=headers, name=name)["key"]


def basic(key, user="ann@x.co"):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{key}".encode()).decode()}


def feed(here, path="", headers=AUTH, status=200, **options):  # noqa: F811
    r = here.client.get(f"/api/odata{path}", headers=headers, params={f"${k}": v for k, v in options.items()})
    assert r.status_code == status, r.text
    return r.json() if "json" in r.headers["content-type"] else r.text


def rpc(here, method, headers=AUTH, **params):  # noqa: F811
    r = here.client.post("/api/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    assert r.status_code == 200, r.text
    return r.json()


def tool(here, name, headers=AUTH, /, wrong=False, **args):  # noqa: F811
    got = rpc(here, "tools/call", headers, name=name, arguments=args)["result"]
    assert got["isError"] == wrong, got
    text = got["content"][0]["text"]
    return text if wrong else json.loads(text)


def test_the_feed_lists_models_and_tables_and_describes_them(here):  # noqa: F811
    assert [e["name"] for e in feed(here)["value"]] == ["sales", "buyers", "invoices", "lines"]
    root = ET.fromstring(feed(here, "/$metadata"))
    ns = "{http://docs.oasis-open.org/odata/ns/edm}"
    sales = next(e for e in root.iter(f"{ns}EntityType") if e.get("Name") == "sales")
    types = {p.get("Name"): p.get("Type") for p in sales.iter(f"{ns}Property")}
    assert types["invoices_inv"] == "Edm.Int64" and types["invoices_unit"] == "Edm.String" and types["invoices_issued"] == "Edm.Date"
    assert types["invoices_total"] in ("Edm.Decimal", "Edm.Double") and not any("ET_" in n for n in types)
    assert sales.find(f"{ns}Key/{ns}PropertyRef").get("Name") == "_row"


def test_adding_up_the_feed_counts_each_row_once(here):  # noqa: F811
    """What Power BI does with it: sums, averages and counts of a column."""
    rows = feed(here, "/sales")["value"]
    real = here.ask(measures=[(a, f) for f in ("invoices_total", "lines_amount") for a in ("sum", "count", "avg")])["rows"][0]
    for i, f in enumerate(("invoices_total", "lines_amount")):
        values = [r[f] for r in rows if r[f] is not None]
        assert [sum(values), len(values), sum(values) / len(values)] == pytest.approx([float(x) for x in real[3 * i:3 * i + 3]])
    by_unit = {u: float(v or 0) for u, v in here.ask(["invoices_unit"], [("sum", "invoices_total")])["rows"]}
    for unit, total in by_unit.items():
        assert sum(r["invoices_total"] or 0 for r in rows if r["invoices_unit"] == unit) == pytest.approx(total)
    assert all(r["invoices_inv"] is not None and r["invoices_buyer"] is not None for r in rows)  # what tables join on is on every row
    assert [r["_row"] for r in rows] == list(range(len(rows)))
    filtered = feed(here, "/sales", filter="lines_item eq 'A'")["value"]  # and so it does within a filter
    want = here.ask(measures=[("sum", "invoices_total")], filters=[{"field": "lines_item", "op": "=", "value": "A"}])["rows"][0][0]
    assert sum(r["invoices_total"] or 0 for r in filtered) == pytest.approx(float(want))


def test_the_options_power_bi_sends(here):  # noqa: F811
    everything = feed(here, "/invoices")["value"]
    assert len(everything) == 60 and set(everything[0]) == {"_row", "inv", "buyer", "unit", "claim", "total", "issued"}
    assert len(feed(here, "/invoices", top="7")["value"]) == 7
    some = feed(here, "/invoices", select="inv,unit", orderby="inv desc", top="2", count="true")
    assert [r["inv"] for r in some["value"]] == [60, 59] and set(some["value"][0]) == {"_row", "inv", "unit"} and some["@odata.count"] == 60
    paged = [r["inv"] for s in (0, 25, 50) for r in feed(here, "/invoices", skip=str(s), top="25", orderby="inv")["value"]]
    assert paged == list(range(1, 61))
    assert feed(here, "/invoices/$count") == "60"
    is_ = lambda f, test: [r["inv"] for r in feed(here, "/invoices", filter=f, orderby="inv")["value"]] == [r["inv"] for r in sorted(  # noqa: E731
        everything, key=lambda r: r["inv"]) if test(r)]
    assert is_("unit eq 'North'", lambda r: r["unit"] == "North")
    assert is_("unit ne 'North'", lambda r: r["unit"] != "North")  # a blank isn't North
    assert is_("unit eq null", lambda r: r["unit"] is None)
    assert is_("inv gt 10 and (claim eq 'DME' or claim eq 'VAX') and not (buyer eq 3)",
               lambda r: r["inv"] > 10 and r["claim"] in ("DME", "VAX") and r["buyer"] != 3)
    assert is_("issued ge 2026-05-01", lambda r: r["issued"] >= "2026-05-01")
    assert is_("startswith(claim,'NC') and contains(unit,'o')", lambda r: r["claim"] == "NCPDP" and "o" in (r["unit"] or ""))
    assert is_("claim in ('DME','VAX')", lambda r: r["claim"] in ("DME", "VAX"))
    assert is_("contains(unit,'%')", lambda r: False)
    for bad, status in ({"filter": "nope eq 1"}, 400), ({"filter": "geo.distance(unit) eq 1"}, 501), ({"apply": "groupby((unit))"}, 501), \
            ({"select": "nope"}, 400), ({"filter": "unit eq 'x' ; drop"}, 501), ({"top": "-1"}, 400), ({"filter": "unit eq"}, 400):
        assert "error" in feed(here, "/invoices", status=status, **bad)
    feed(here, "/nope", status=404)
    feed(here, "/invoices(1)", status=501)


def test_quotes_in_a_filter_stay_a_value():
    tree = odata.Filter("unit eq 'O''Hare; drop table x --'", {"unit": "unit"}).read()
    assert tree.find(exp.Literal).name == "O'Hare; drop table x --" and tree.sql("postgres").count("''") == 1


def test_a_data_key_reads_as_its_owner_and_nothing_else(here):  # noqa: F811
    ann, dev = here.person("ann@x.co"), here.person("dev@x.co", "operator", tags=[])
    key = key_for(here, ann)
    assert feed(here, headers=basic(key))["value"] == []  # given nothing yet
    here.post("/api/models/sales/limits", method="PUT", fields=["invoices_unit", "invoices_claim"])
    here.post("/api/models/sales/limits/ann@x.co", method="PUT", rules=[{"invoices_unit": ["North", "South"], "invoices_claim": ["DME"]}])
    assert [e["name"] for e in feed(here, headers=basic(key))["value"]] == ["sales"]
    rows = feed(here, "/sales", headers=basic(key))["value"]
    assert rows and {(r["invoices_unit"], r["invoices_claim"]) for r in rows} == {("North", "DME"), ("South", "DME")}
    assert feed(here, "/sales/$count", headers=basic(key)) == str(len(rows))
    assert feed(here, "/sales", headers=basic(key), filter="invoices_claim eq 'VAX' or 1 eq 1")["value"] == rows
    feed(here, "/invoices", headers=basic(key), status=404)
    for how in ({"Authorization": f"Bearer {key}"},):
        assert feed(here, headers=how)["value"]
    assert here.client.get(f"/api/odata?key={key}").status_code == 200
    for path in ("/api/sources", "/api/models", "/api/data-keys", "/api/models/sales"):  # it isn't a sign-in
        assert here.client.get(path, headers={"Authorization": f"Bearer {key}"}).status_code == 401
    r = here.client.get("/api/odata")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert here.client.get("/api/odata", headers=basic("etd_wrong")).status_code == 401
    [listed] = here.client.get("/api/data-keys", headers=ann).json()["keys"]
    assert listed["last_used_at"] and key not in str(listed)
    assert here.client.delete(f"/api/data-keys/{listed['id']}", headers=dev).status_code == 404  # not theirs
    assert here.client.post("/api/data-keys", headers=AUTH, json={"name": "x"}).status_code == 409  # the API token is nobody
    here.signin.directory.set_disabled("ann@x.co", True)
    assert here.client.get("/api/odata", headers=basic(key)).status_code == 401
    here.signin.directory.set_disabled("ann@x.co", False)
    assert here.client.delete(f"/api/data-keys/{listed['id']}", headers=here.person("ann@x.co")).status_code == 200
    assert here.client.get("/api/odata", headers=basic(key)).status_code == 401


def test_an_assistant_can_find_and_ask(here):  # noqa: F811
    hello = rpc(here, "initialize", protocolVersion="2025-03-26", capabilities={}, clientInfo={"name": "t", "version": "1"})["result"]
    assert hello["protocolVersion"] == "2025-03-26" and "tools" in hello["capabilities"] and hello["instructions"]
    assert here.client.post("/api/mcp", headers=AUTH, json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    assert [t["name"] for t in rpc(here, "tools/list")["result"]["tools"]] == ["list_data", "describe_data", "query_data"]
    assert [d["name"] for d in tool(here, "list_data")["data"]] == ["sales", "buyers", "invoices", "lines"]
    assert [d["name"] for d in tool(here, "list_data", contains="region")["data"]] == ["sales", "buyers"]
    kinds = {c["name"]: c["kind"] for c in tool(here, "describe_data", name="Sales")["columns"]}
    assert kinds["invoices_total"] == "number" and kinds["invoices_issued"] == "date"
    got = tool(here, "query_data", name="sales", group_by=["invoices_unit"], totals=[{"column": "invoices_total", "how": "sum"}],
               filters=[{"column": "invoices_claim", "is": "=", "value": "DME"}], order_by=[{"column": "sum_invoices_total", "descending": True}], limit=2)
    want = here.ask(["invoices_unit"], [("sum", "invoices_total")], filters=[{"field": "invoices_claim", "op": "=", "value": "DME"}],
                    order=[{"field": "sum_invoices_total", "dir": "desc"}])["rows"][:2]
    assert [[r[0], float(r[1])] for r in got["rows"]] == [[r[0], float(r[1])] for r in want] and got["more_rows"]
    table = tool(here, "query_data", name="lines", group_by=["item"], totals=[{"column": "amount", "how": "sum"}])
    assert [r[0] for r in table["rows"]] == ["A", "B", "C"]
    assert "no column nope" in tool(here, "query_data", wrong=True, name="sales", group_by=["nope"])
    assert "no model or table" in tool(here, "describe_data", wrong=True, name="nope")
    assert "list" in tool(here, "query_data", wrong=True, name="sales", group_by="invoices_unit")
    assert rpc(here, "tools/call", name="run_sql", arguments={"sql": "select 1"})["error"]["code"] == -32602
    assert rpc(here, "resources/list")["error"]["code"] == -32601
    assert here.client.get("/api/mcp", headers=AUTH).status_code == 405
    assert here.client.post("/api/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}).status_code == 401


def test_an_assistant_sees_only_its_persons_rows(here):  # noqa: F811
    ann = here.person("ann@x.co")
    h = {"Authorization": f"Bearer {key_for(here, ann)}"}
    assert tool(here, "list_data", h) == {"data": []}
    here.post("/api/models/sales/limits", method="PUT", fields=["invoices_unit"])
    here.post("/api/models/sales/limits/ann@x.co", method="PUT", rules=[{"invoices_unit": ["East"]}])
    for _ in range(2):  # from the real rows, then the kept totals
        got = tool(here, "query_data", h, name="sales", group_by=["invoices_unit"])
        assert got["rows"] == [["East"]] and got["you_see"] == "invoices_unit East"
        here.fast.refresh_due()
    assert "no model or table" in tool(here, "query_data", h, wrong=True, name="invoices", group_by=["unit"])


def test_calculations_in_a_model(here):  # noqa: F811
    here.post("/api/models", name="calc", sql="select i.unit, i.total * 2 as twice, i.claim || '!' as loud from invoices i")
    row = feed(here, "/calc")["value"][0]
    assert isinstance(row["twice"], (int, float)) and row["loud"].endswith("!")


def test_a_read_that_fails_part_way_breaks_off():
    freed = []

    def read(sink):
        sink(["a"], [[1], [2]])
        raise RuntimeError("the database went away")

    out = exports.stream(read, '{"value": [', lambda rows, n: ",".join(str(r[0]) for r in rows), "]}", 0, lambda: freed.append(1))
    got = b""
    with pytest.raises(RuntimeError):
        for part in out:
            got += part
    assert got.strip() == b'{"value": [1,2' and freed == [1]


def test_keys_are_not_in_the_servers_log():
    import logging

    from eyetable.cli import _hide_keys

    r = logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s"', ("1.2.3.4", "GET", "/api/mcp?key=etd_abc&x=1"), None)
    assert _hide_keys(r) and r.getMessage() == '1.2.3.4 - "GET /api/mcp?key=...&x=1"'
