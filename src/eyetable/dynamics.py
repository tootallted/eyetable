"""Microsoft Dynamics as a database source: Business Central, and Dynamics 365 (Dataverse).

Both are read through Microsoft's own web APIs, signed in as an app registration (no person, no MFA),
and never written to. A connection is written like any other connection string:

  Dynamics=BusinessCentral;Tenant=contoso.com;Environment=Production;Company=CRONUS;ClientId=…;ClientSecret=…
  Dynamics=365;Url=https://contoso.crm.dynamics.com;Tenant=contoso.com;ClientId=…;ClientSecret=…

The source is a "dbtable" source, so choosing tables, incremental loads, natural keys, the load queue and
schedules work as they do for a database. The client secret is kept as the connection's password.

What Microsoft's APIs do that shapes this:

  * Rows come in pages, each naming the next. A next page is only followed on the same host, since the
    request carries the sign-in.
  * Too many requests get a 429 saying how long to wait. eyetable waits, and reads one page at a time.
  * Business Central won't list a document's lines (sales invoice lines and the like) by themselves. They're
    read through their documents instead.
  * Business Central writes "no date" as 0001-01-01, which is loaded as empty.
  * Neither says which rows were deleted. A full load finds those.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Iterator
from decimal import Decimal
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from eyetable import loadlog
from eyetable.connectors.base import Connector, Record
from eyetable.dbconnect import ConnectionError_, Prepared, db_tables
from eyetable.models import ColumnInfo, DatasetInfo
from eyetable.network import Network

BC_HOST = "api.businesscentral.dynamics.com"
STANDARD_API = "v2.0"
PAGE_ROWS = 5000
ATTEMPTS = 7  # for one request, when the service is busy or drops the connection
LONGEST_WAIT = 300  # seconds
BC, D365 = "businesscentral", "365"
_KINDS = {"businesscentral": BC, "business central": BC, "bc": BC, "365": D365, "dynamics365": D365, "dynamics 365": D365,
          "dataverse": D365, "crm": D365}
_SETTINGS = {"dynamics", "tenant", "environment", "company", "api", "url", "clientid", "clientsecret", "password", "pwd"}
_ORG = re.compile(r"[a-z0-9-]+\.(?:api\.)?crm\d*\.(?:dynamics\.com|dynamics\.cn|microsoftdynamics\.us|appsplatform\.us)")
_TENANT = re.compile(r"[A-Za-z0-9.-]+")
_API = re.compile(r"[A-Za-z0-9_-]+/[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+")
_NO_LINES = re.compile(r"must specify an? (?:id or a )?document id", re.I)
_ENCODED = re.compile(r"_x([0-9A-Fa-f]{4})_")
_FORMATTED = "@OData.Community.Display.V1.FormattedValue"


def is_dynamics(text: str) -> bool:
    return bool(re.match(r"\s*dynamics\s*=", text or "", re.I))


def prepare(pairs: list[tuple[str, str]]) -> tuple[Prepared, str | None]:
    """(the connection, its client secret) from a Dynamics=… connection string's settings."""
    given = {k.strip().lower().replace(" ", ""): v.strip() for k, v in pairs}
    unknown = sorted(set(given) - _SETTINGS)
    if unknown:
        raise ConnectionError_(f"a Dynamics connection has no setting called {', '.join(unknown)}")
    blank = [k.strip() for k, v in pairs if re.fullmatch(r"\s*<.*>\s*", v)]
    if blank:
        raise ConnectionError_(f"fill in {', '.join(blank)} (the example in angle brackets is still there)")
    kind = _KINDS.get(given.get("dynamics", "").lower())
    if kind is None:
        raise ConnectionError_("say which: Dynamics=BusinessCentral or Dynamics=365")
    needs = {"tenant": "Tenant", "clientid": "ClientId", **({"environment": "Environment"} if kind == BC else {"url": "Url"})}
    missing = [name for key, name in needs.items() if not given.get(key)]
    if missing:
        raise ConnectionError_(f"the connection still needs {', '.join(missing)}")
    if not _TENANT.fullmatch(given["tenant"]):
        raise ConnectionError_("Tenant is the customer's Microsoft tenant: its ID, or a domain such as contoso.com")
    config = {"kind": kind, "tenant": given["tenant"], "client_id": given["clientid"]}
    secret = given.get("clientsecret") or given.get("password") or given.get("pwd") or None
    if kind == BC:
        apis = [a.strip().strip("/") for a in given.get("api", "").split(",") if a.strip()]
        for a in apis:
            if a != STANDARD_API and not _API.fullmatch(a):
                raise ConnectionError_(f"Api={a} isn't a custom API's publisher/group/version")
        config.update(environment=given["environment"], company=given.get("company") or None, apis=apis or [STANDARD_API])
        server, database = f"Business Central {given['environment']} ({given['tenant']})", given.get("company") or ""
    else:
        host = (urllib.parse.urlsplit(given["url"] if "://" in given["url"] else "https://" + given["url"]).hostname or "").lower()
        if not _ORG.fullmatch(host):
            raise ConnectionError_("Url is the Dynamics 365 address, such as https://contoso.crm.dynamics.com")
        config["host"] = host
        server, database = host, ""
    return Prepared({"dynamics": config}, secret, server, database), secret


def describe(config: dict[str, Any]) -> str:
    """The connection string back, without its secret."""
    c = config["dynamics"]
    if c["kind"] == BC:
        parts = [("Dynamics", "BusinessCentral"), ("Tenant", c["tenant"]), ("Environment", c["environment"]),
                 ("Company", c.get("company")), ("Api", ",".join(c["apis"]) if c["apis"] != [STANDARD_API] else None)]
    else:
        parts = [("Dynamics", "365"), ("Url", f"https://{c['host']}"), ("Tenant", c["tenant"])]
    from eyetable.dbconnect import build_odbc

    return build_odbc([(k, v) for k, v in [*parts, ("ClientId", c["client_id"])] if v])


class DynamicsConnector(Connector):
    """Chosen tables of one Business Central company or Dynamics 365 environment. Config: "dynamics" (from
    prepare), "password" (the client secret) and the tables, as DbTableConnector has them."""

    type = "dbtable"
    reads_since = True

    def __init__(self, config: dict[str, Any], network: Network | None = None):
        super().__init__(config)
        self.about = config["dynamics"]
        self.bc = self.about["kind"] == BC
        self.warnings: list[str] = []
        self._client = (network or Network()).http_client(timeout=httpx.Timeout(600, connect=30))
        self._token: tuple[str, float] | None = None
        self._company_url: str | None = None
        self._models: dict[str, dict[str, Any]] = {}  # Business Central: api -> what its $metadata says
        host = BC_HOST if self.bc else self.about["host"]
        self._origin = f"https://{host}"
        if self.bc:
            path = "/".join(urllib.parse.quote(p, safe="") for p in (self.about["tenant"], self.about["environment"]))
            self._root = f"{self._origin}/v2.0/{path}/api"
        else:
            self._root = f"{self._origin}/api/data/v9.2"

    def close(self) -> None:
        self._client.close()

    # -- asking --------------------------------------------------------------------

    def _sign_in(self, fresh: bool = False) -> str:
        if self._token and not fresh and time.monotonic() < self._token[1]:
            return self._token[0]
        if not self.config.get("password"):
            raise ConnectionError_("the connection has no ClientSecret")
        r = self._send("POST", f"https://login.microsoftonline.com/{self.about['tenant']}/oauth2/v2.0/token", data={
            "grant_type": "client_credentials", "client_id": self.about["client_id"], "client_secret": self.config["password"],
            "scope": f"{self._origin}/.default"})
        body = _json(r)
        if r.status_code != 200 or not body.get("access_token"):
            raise ConnectionError_(_sign_in_problem(body, r.status_code))
        self._token = (body["access_token"], time.monotonic() + max(60, int(body.get("expires_in", 3600)) - 300))
        return self._token[0]

    def _send(self, method: str, url: str, **options: Any) -> httpx.Response:
        """One request, sent again after a wait when Microsoft says it's busy or the connection drops."""
        host = urllib.parse.urlsplit(url).hostname
        for attempt in range(1, ATTEMPTS + 1):
            wait = min(LONGEST_WAIT, 2 ** attempt)
            try:
                r = self._client.request(method, url, **options)
            except httpx.TransportError as exc:
                if attempt == ATTEMPTS:
                    raise ConnectionError_(f"couldn't reach {host}: {exc or type(exc).__name__}") from None
                why = "didn't answer"
            else:
                if r.status_code not in (429, 502, 503, 504) or attempt == ATTEMPTS:
                    return r
                wait = _retry_after(r) or wait
                why = "asked eyetable to slow down" if r.status_code == 429 else f"is busy ({r.status_code})"
            loadlog.emit("warn", f"{host} {why}; trying again in {wait:.0f} s")
            time.sleep(wait)
        raise AssertionError("unreachable")

    def _get(self, url: str, accept: str = "application/json", prefer: str | None = None) -> httpx.Response:
        if not url.startswith(self._origin + "/"):  # the request carries the sign-in: it goes nowhere else
            raise ConnectionError_("the next page is at another address, so it wasn't followed")
        headers = {"Accept": accept, "OData-MaxVersion": "4.0", "OData-Version": "4.0", **({"Prefer": prefer} if prefer else {})}
        if self.bc:
            headers["Data-Access-Intent"] = "ReadOnly"  # from Business Central's read replica: its users aren't slowed down
        r = self._send("GET", url, headers={**headers, "Authorization": f"Bearer {self._sign_in()}"})
        if r.status_code == 401:  # the sign-in may have ended early
            r = self._send("GET", url, headers={**headers, "Authorization": f"Bearer {self._sign_in(fresh=True)}"})
        if r.status_code >= 400:
            raise _Refused(self._problem(r), r.status_code)
        return r

    def _problem(self, r: httpx.Response) -> str:
        error = _json(r).get("error")
        said = str((error.get("message") if isinstance(error, dict) else error) or r.reason_phrase or "no reason given")
        said = said.split("CorrelationId:")[0].strip()[:400]
        if r.status_code in (401, 403):
            where = ("Business Central, open Microsoft Entra Applications, and check this app is there, enabled, with permission "
                     "sets that can read the table") if self.bc else (
                    "the Power Platform admin center, check this app is an application user of the environment, with a "
                    "security role that can read the table")
            return f"Microsoft signed the app in, but it isn't allowed to read this ({said}). In {where}"
        if r.status_code == 404 and self.bc:
            return f"not found ({said}). Check the Environment name, and that the table still exists"
        return f"{said} (status {r.status_code})"

    def _pages(self, url: str) -> Iterator[list[dict[str, Any]]]:
        prefer = f"odata.maxpagesize={PAGE_ROWS}" + ("" if self.bc else ',odata.include-annotations="OData.Community.Display.V1.FormattedValue"')
        seen = set()
        while url:
            if url in seen:
                raise ConnectionError_("the API answered with the same page twice, so the load was stopped")
            seen.add(url)
            body = _json(self._get(url, prefer=prefer))
            if not isinstance(body.get("value"), list):
                raise ConnectionError_("the API's answer wasn't a list of rows")
            yield body["value"]
            url = body.get("@odata.nextLink") or ""

    # -- what's there --------------------------------------------------------------

    def _company(self, api: str) -> str:
        """The address of the chosen company, in one of its APIs."""
        if self._company_url is None:
            companies = [c for page in self._pages(f"{self._root}/{STANDARD_API}/companies") for c in page]
            wanted = (self.about.get("company") or "").lower()
            found = [c for c in companies if wanted in (str(c.get("name", "")).lower(), str(c.get("displayName", "")).lower(),
                                                        str(c.get("id", "")).lower())] if wanted else companies
            names = ", ".join(sorted(str(c.get("name")) for c in companies)) or "none this app can see"
            if len(found) != 1:
                raise ConnectionError_((f"there's no company named {self.about['company']}" if wanted else "add Company= to say which company")
                                       + f"; the environment has: {names}")
            self._company_url = f"companies({found[0]['id']})"
        return f"{self._root}/{api}/{self._company_url}"

    def _model(self, api: str) -> dict[str, Any]:
        """A Business Central API's tables: {"sets": {table: type}, "types": {type: {"columns", "children"}}}."""
        if api not in self._models:
            self._models[api] = _read_metadata(self._get(f"{self._root}/{api}/$metadata", accept="application/xml").content)
        return self._models[api]

    def _definitions(self) -> list[dict[str, Any]]:
        url = f"{self._root}/EntityDefinitions?$select=LogicalName,EntitySetName,IsIntersect"
        return [d for page in self._pages(url) for d in page if d.get("EntitySetName") and not d.get("IsIntersect")]

    def objects(self) -> list[dict[str, Any]]:
        """Every table there is, for choosing from."""
        if self.bc:
            for api in self.about["apis"]:
                self._company(api)  # a wrong company is said now, not at the first load
            found = [(api, name) for api in self.about["apis"] for name in self._model(api)["sets"]
                     if name not in ("companies", "subscriptions", "entityDefinitions", "apicategoryroutes")]
        else:
            found = [("dataverse", d["LogicalName"]) for d in self._definitions()]
        return [{"schema": s, "name": n, "kind": "table", "rows": None} for s, n in sorted(found)]

    def test(self) -> None:
        if self.bc:
            self._company(self.about["apis"][0])
        else:
            self._get(f"{self._root}/WhoAmI")

    def _item(self, key: str) -> dict[str, Any]:
        for item in db_tables(self.config):
            if item["key"] == key:
                return item
        raise KeyError(f"this source has no table {key!r}")

    def _table(self, item: dict[str, Any]) -> tuple[str, dict[str, str]]:
        """(a table's address, its columns' types)."""
        name = item["table"]
        if self.bc:
            model = self._model(item["schema"])
            if name not in model["sets"]:
                raise ConnectionError_(f"Business Central no longer has a table {name} in {item['schema']}")
            return f"{self._company(item['schema'])}/{name}", model["types"][model["sets"][name]]["columns"]
        if not re.fullmatch(r"[A-Za-z0-9_]+", name):
            raise ConnectionError_(f"{name} isn't a table's name")
        one = f"{self._root}/EntityDefinitions(LogicalName='{name}')"
        try:
            entity = _json(self._get(f"{one}?$select=EntitySetName"))["EntitySetName"]
        except _Refused as exc:
            if exc.status == 404:
                raise ConnectionError_(f"Dynamics 365 no longer has a table {name}") from None
            raise
        columns: dict[str, str] = {}
        for page in self._pages(f"{one}/Attributes?$select=LogicalName,AttributeType,AttributeOf,IsValidForRead"):
            for a in page:
                kind = a.get("AttributeType")
                if a.get("IsValidForRead") is False or a.get("AttributeOf") or kind in _UNREADABLE:
                    continue
                columns[a["LogicalName"]] = kind
                if kind in _NAMED:  # its label, or the name of what it points to, beside the code or ID
                    columns[a["LogicalName"] + "name"] = "String"
        return f"{self._root}/{entity}", columns

    def discover(self) -> list[DatasetInfo]:
        return [self.metadata(item["key"]) for item in db_tables(self.config)]

    def metadata(self, key: str) -> DatasetInfo:
        item = self._item(key)
        url, columns = self._table(item)
        rows = None
        if self.bc:
            try:
                rows = int(self._get(f"{url}/$count", accept="text/plain").text.strip().lstrip("\ufeff"))
            except (_Refused, ValueError):
                pass  # not every table can be counted (a document's lines can't)
        return DatasetInfo(key=item["key"], name=item["name"], kind="table", row_count=rows,
                           columns=[ColumnInfo(n, _TYPES.get(t, "varchar"), True) for n, t in columns.items()],
                           detail={"schema": item["schema"], "table": item["table"], "label": self.config.get("label")})

    def origin(self, key: str) -> str:
        item = self._item(key)
        return f"{self.config.get('label', 'Dynamics')}/{item['schema']}.{item['table']}"

    # -- rows ----------------------------------------------------------------------

    def read(self, key: str, batch_size: int = 1000, since: tuple | None = None, split: str | None = None) -> Iterator[list[Record]]:
        """A table's rows; with `since` = (column, value, inclusive), only those past the value."""
        item = self._item(key)
        url, columns = self._table(item)
        shape = _shape_bc if self.bc else _shape_365
        ask = url
        if since:
            column, value, inclusive = since
            if column not in columns:
                raise ConnectionError_(f"{item['table']} has no column {column}")
            field = f"_{column}_value" if columns[column] in _POINTERS else column
            wanted = f"{field} {'ge' if inclusive else 'gt'} {_literal(value, columns[column])}"
            ask = f"{url}?$filter={urllib.parse.quote(wanted, safe='')}"
        try:
            for page in self._pages(ask):
                rows = [shape(r, columns) for r in page]
                for i in range(0, len(rows), batch_size):
                    yield rows[i:i + batch_size]
        except _Refused as exc:
            if not (self.bc and _NO_LINES.search(str(exc))):
                raise
            yield from self._lines(item, columns, batch_size, since)

    def _lines(self, item: dict[str, Any], columns: dict[str, str], batch_size: int, since: tuple | None) -> Iterator[list[Record]]:
        """A document's lines, which Business Central only gives along with their documents."""
        from eyetable import incremental

        model, name = self._model(item["schema"]), item["table"]
        kind = model["sets"][name]
        through = [(parent, child) for parent, t in model["sets"].items() if parent != "companies"
                   for child, of in model["types"][t]["children"].items() if of == kind]
        if not through:
            raise ConnectionError_(f"Business Central only gives {name} one document at a time, and doesn't say which documents they're in")
        loadlog.step(f"Business Central gives {name} only with their documents; reading them through {', '.join(p for p, _ in through)}")

        seen: set[str] = set()

        def once(found: list[dict[str, Any]]) -> list[Record]:
            """The lines not met yet: two kinds of document can give the same one."""
            kept = []
            for r in found:
                if len(through) > 1 and r.get("id"):
                    if r["id"] in seen:
                        continue
                    seen.add(r["id"])
                kept.append(_shape_bc(r, columns))
            return kept

        def rows() -> Iterator[list[Record]]:
            for parent, child in through:  # lines can belong to more than one kind of document
                for page in self._pages(f"{self._company(item['schema'])}/{parent}?$select=id&$expand={child}"):
                    batch: list[Record] = []
                    for document in page:
                        batch += once(document.get(child) or [])
                        if document.get(f"{child}@odata.nextLink"):
                            for more in self._pages(document[f"{child}@odata.nextLink"]):
                                batch += once(more)
                        while len(batch) >= batch_size:
                            yield batch[:batch_size]
                            batch = batch[batch_size:]
                    if batch:
                        yield batch

        yield from incremental.newer(rows(), *since) if since else rows()

    def sample(self, key: str, rows: int = 20) -> list[Record]:
        item = self._item(key)
        url, columns = self._table(item)
        try:
            found = _json(self._get(f"{url}?$top={int(rows)}", prefer=None if self.bc else
                                    'odata.include-annotations="OData.Community.Display.V1.FormattedValue"')).get("value", [])
        except _Refused as exc:
            if not (self.bc and _NO_LINES.search(str(exc))):
                raise
            return super().sample(key, rows)
        return [(_shape_bc if self.bc else _shape_365)(r, columns) for r in found[:rows]]


class _Refused(ConnectionError_):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


# -- Microsoft's values as eyetable's ----------------------------------------------------

_POINTERS = {"Lookup", "Customer", "Owner"}
_NAMED = _POINTERS | {"Picklist", "State", "Status"}
_UNREADABLE = {"Virtual", "EntityName", "ManagedProperty", "PartyList", "CalendarRules"}
_TYPES = {
    "Edm.DateTimeOffset": "timestamp", "Edm.Date": "date", "Edm.Decimal": "decimal", "Edm.Double": "double", "Edm.Int16": "integer",
    "Edm.Int32": "integer", "Edm.Int64": "bigint", "Edm.Boolean": "boolean", "Edm.Guid": "uuid",
    "DateTime": "timestamp", "Decimal": "decimal", "Money": "decimal", "Double": "double", "Integer": "integer", "BigInt": "bigint",
    "Boolean": "boolean", "Uniqueidentifier": "uuid", "Lookup": "uuid", "Customer": "uuid", "Owner": "uuid",
    "Picklist": "integer", "State": "integer", "Status": "integer"}
_DECIMALS = {"Edm.Decimal", "Decimal", "Money"}
_TIMES = {"Edm.DateTimeOffset", "Edm.Date", "DateTime"}


def _json(r: httpx.Response) -> dict[str, Any]:
    try:
        body = json.loads(r.content, parse_float=Decimal)
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _when(value: str) -> Any:
    """A date or time; None for Business Central's "no date" (the year 1)."""
    if value.startswith("0001-01-01"):
        return None
    try:
        if len(value) == 10:
            return dt.date.fromisoformat(value)
        return dt.datetime.fromisoformat(re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00"))
    except ValueError:
        return value


def _value(value: Any, kind: str) -> Any:
    if kind in _TIMES and isinstance(value, str):
        return _when(value)
    if kind in _DECIMALS and isinstance(value, int) and not isinstance(value, bool):
        return Decimal(value)  # 5 and 5.25 are the same column
    if kind not in _DECIMALS and isinstance(value, Decimal):
        return float(value)
    if kind == "enum" and isinstance(value, str):
        return _ENCODED.sub(lambda m: chr(int(m.group(1), 16)), value).strip()  # "Blanket_x0020_Order"
    return value


def _shape_bc(row: dict[str, Any], columns: dict[str, str]) -> Record:
    return {name: _value(row.get(name), kind) for name, kind in columns.items()}


def _shape_365(row: dict[str, Any], columns: dict[str, str]) -> Record:
    out: Record = {}
    for name, kind in columns.items():
        if name in out:  # a label, put in by its own column
            continue
        field = f"_{name}_value" if kind in _POINTERS else name
        out[name] = _value(row.get(field), kind)
        if kind in _NAMED:
            out[name + "name"] = row.get(field + _FORMATTED)
    return out


def _literal(value: Any, kind: str) -> str:
    """A value to compare a column with, as OData writes it."""
    if isinstance(value, dt.datetime):
        if kind == "Edm.Date":
            return value.date().isoformat()
        utc = value.astimezone(dt.timezone.utc) if value.tzinfo else value
        fraction = f".{utc.microsecond:06d}".rstrip("0") if utc.microsecond else ""
        return utc.strftime("%Y-%m-%dT%H:%M:%S") + fraction + "Z"
    if isinstance(value, dt.date):
        return value.isoformat() if kind != "Edm.DateTimeOffset" else f"{value.isoformat()}T00:00:00Z"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float, Decimal)):
        return str(value)
    if kind in ("Edm.Guid", "Uniqueidentifier", *_POINTERS) and re.fullmatch(r"[0-9a-fA-F-]{36}", str(value)):
        return str(value)
    return "'" + str(value).replace("'", "''") + "'"


def _read_metadata(xml: bytes) -> dict[str, Any]:
    if b"<!DOCTYPE" in xml[:2000] or b"<!ENTITY" in xml:
        raise ConnectionError_("Business Central's list of tables couldn't be read")
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        raise ConnectionError_("Business Central's list of tables couldn't be read") from None
    bare = lambda tag: tag.rpartition("}")[2]  # noqa: E731
    types: dict[str, dict[str, Any]] = {}
    sets: dict[str, str] = {}
    for node in root.iter():
        if bare(node.tag) == "EntityType":
            columns, children = {}, {}
            for p in node:
                kind = p.get("Type", "")
                if bare(p.tag) == "Property" and kind != "Edm.Stream":
                    columns[p.get("Name", "")] = kind if kind.startswith(("Edm.", "Collection(")) else "enum"
                elif bare(p.tag) == "NavigationProperty" and kind.startswith("Collection("):
                    children[p.get("Name", "")] = kind[len("Collection("):-1].rpartition(".")[2]
            types[node.get("Name", "")] = {"columns": columns, "children": children}
        elif bare(node.tag) == "EntitySet":
            sets[node.get("Name", "")] = node.get("EntityType", "").rpartition(".")[2]
    return {"sets": {s: t for s, t in sets.items() if t in types}, "types": types}


def _retry_after(r: httpx.Response) -> float | None:
    given = r.headers.get("Retry-After", "").strip()
    try:
        seconds = float(given)
    except ValueError:
        try:
            seconds = (parsedate_to_datetime(given) - dt.datetime.now(dt.timezone.utc)).total_seconds()
        except (TypeError, ValueError):
            return None
    return min(LONGEST_WAIT, max(1.0, seconds))


def _sign_in_problem(body: dict[str, Any], status: int) -> str:
    said = str(body.get("error_description") or body.get("error") or f"status {status}").splitlines()[0]
    code = re.search(r"AADSTS\d+", said)
    hint = {"AADSTS7000215": "the ClientSecret is wrong: use the secret's Value, not its ID",
            "AADSTS7000222": "the ClientSecret has expired: make a new one in the app registration, and put it in here",
            "AADSTS700016": "there's no app with this ClientId in that Tenant",
            "AADSTS90002": "there's no such Tenant"}.get(code.group(0) if code else "")
    return f"Microsoft didn't sign the app in: {hint or said[:300]}" + (f" ({code.group(0)})" if hint and code else "")
