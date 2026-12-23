"""API sources defined by a Postman collection (v2.0 / v2.1 export).

Anything you can run in Postman can be a source: export the collection (and
optionally an environment) and register it. Each request becomes a dataset.

Config:
    {"collection": {...exported collection...},
     "environment": {...exported environment...} | null,
     "variables": {"baseUrl": "..."},          # overrides, highest precedence
     "records_path": {"Users/List users": "data.items"},
     "allow_methods": ["POST"],                 # beyond GET, opt in explicitly
     "probe": true,                             # GET each request during discovery
     "timeout": 30,
     "client_cert": {"pem": "...", "host": "api.example.com"},  # for APIs that require one (see eyetable.tls)
     "pagination": {"Users/List users": {"type": "page", "size_param": "per_page", "size": 100}}}

Pagination is per request; see `pagination_settings` for each strategy's
options. Every strategy stops after `max_pages` and fails rather than silently
truncating if the API still reports more.

Supported: folders, collection/environment/override variables (including
nested and `{{$guid}}`-style dynamic ones), path variables, query params,
headers, raw / urlencoded / formdata (text) / graphql bodies, bearer, basic,
API key and OAuth2-access-token auth with folder/collection inheritance, and
page-number / offset / cursor / next-link pagination.
Not supported: pre-request and test scripts (they are JavaScript), file uploads,
and auth types that need a signing flow (AWS, Hawk, digest, NTLM, ...).
"""

import base64
import csv
import datetime as dt
import io
import json
import random
import re
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx

from eyetable.connectors.base import Connector, Record
from eyetable.credentials import env_ref
from eyetable.identifiers import sanitize
from eyetable.network import Network
from eyetable.tls import mounts
from eyetable.xmldata import XmlDocument, parse_xml, type_columns
from eyetable.models import ColumnInfo, DatasetInfo
from eyetable.types import infer_columns

_VAR = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_RECORD_KEYS = ("data", "items", "results", "records", "value", "rows", "entries", "objects")
_DYNAMIC = {
    "$guid": lambda: str(uuid.uuid4()),
    "$randomUUID": lambda: str(uuid.uuid4()),
    "$timestamp": lambda: str(int(time.time())),
    "$isoTimestamp": lambda: dt.datetime.now(dt.timezone.utc).isoformat(),
    "$randomInt": lambda: str(random.randint(0, 1000)),
}


class UnresolvedVariableError(ValueError):
    pass


class UnsupportedRequestError(ValueError):
    pass


class PaginationLimitError(RuntimeError):
    pass


# -- collection parsing ---------------------------------------------------


@dataclass
class PostmanRequest:
    key: str  # folder path + request name, e.g. "Users/List users"
    name: str
    method: str
    url: Any  # str or Postman url object
    headers: list[dict]
    body: dict | None
    auth: dict | None  # effective auth after folder/collection inheritance


def unwrap_collection(data: dict) -> dict:
    """Accept both a file export and the Postman API's {"collection": {...}} shape."""
    if "info" not in data and isinstance(data.get("collection"), dict):
        data = data["collection"]
    schema = data.get("info", {}).get("schema", "")
    if "item" not in data or ("v2.0" not in schema and "v2.1" not in schema):
        raise ValueError("not a Postman v2.0/v2.1 collection export")
    return data


def unwrap_environment(data: dict) -> dict:
    if "values" not in data and isinstance(data.get("environment"), dict):
        data = data["environment"]
    if not isinstance(data.get("values"), list):
        raise ValueError("not a Postman environment export")
    return data


def _effective_auth(own: dict | None, inherited: dict | None) -> dict | None:
    if own is None or own.get("type") == "inherit":
        return inherited
    return own


def iter_requests(collection: dict) -> Iterator[PostmanRequest]:
    seen: dict[str, int] = {}

    def walk(items: list, path: list[str], inherited: dict | None) -> Iterator[PostmanRequest]:
        for item in items:
            name = item.get("name") or "request"
            if "item" in item:
                yield from walk(item["item"], [*path, name], _effective_auth(item.get("auth"), inherited))
                continue
            request = item.get("request")
            if request is None:
                continue
            if isinstance(request, str):
                request = {"url": request, "method": "GET"}
            key = "/".join([*path, name])
            seen[key] = seen.get(key, 0) + 1
            if seen[key] > 1:
                key = f"{key} ({seen[key]})"
            yield PostmanRequest(
                key=key,
                name=name,
                method=(request.get("method") or "GET").upper(),
                url=request.get("url", ""),
                headers=request.get("header") if isinstance(request.get("header"), list) else [],
                body=request.get("body"),
                auth=_effective_auth(request.get("auth"), inherited),
            )

    yield from walk(collection.get("item", []), [], collection.get("auth"))


def build_variables(collection: dict, environment: dict | None, overrides: dict | None) -> dict[str, str]:
    """Postman precedence, lowest to highest: collection, environment, overrides."""
    values: dict[str, Any] = {}
    for var in collection.get("variable", []) or []:
        if not var.get("disabled") and "key" in var:
            values[var["key"]] = var.get("value")
    for var in (environment or {}).get("values", []):
        if var.get("enabled", True) and "key" in var:
            values[var["key"]] = var.get("value")
    values.update(overrides or {})
    return {k: "" if v is None else str(v) for k, v in values.items()}


def resolve(text: str, variables: dict[str, str]) -> str:
    unresolved: set[str] = set()

    def sub(match: re.Match) -> str:
        name = match.group(1)
        if name in variables:
            return variables[name]
        if name in _DYNAMIC:
            return _DYNAMIC[name]()
        unresolved.add(name)
        return match.group(0)

    for _ in range(10):  # variables may reference other variables
        unresolved.clear()
        new = _VAR.sub(sub, text)
        if new == text:
            break
        text = new
    if unresolved:
        raise UnresolvedVariableError(f"undefined Postman variable(s): {', '.join(sorted(unresolved))}")
    return text


def _pairs(entries: list[dict] | None) -> list[tuple[str, str]]:
    return [
        (e["key"], "" if e.get("value") is None else str(e["value"]))
        for e in entries or []
        if not e.get("disabled") and e.get("key") is not None
    ]


def raw_url(url: Any) -> str:
    if isinstance(url, str):
        return url
    raw = url.get("raw")
    if not raw:
        host = url.get("host", "")
        host = ".".join(host) if isinstance(host, list) else host
        path = url.get("path", "")
        path = "/".join(p if isinstance(p, str) else p.get("value", "") for p in path) if isinstance(path, list) else path
        raw = f"{url['protocol']}://{host}" if url.get("protocol") else host
        if path:
            raw += "/" + path.lstrip("/")
        query = "&".join(f"{k}={v}" for k, v in _pairs(url.get("query")))
        if query:
            raw += "?" + query
    for var in url.get("variable", []) or []:
        if var.get("key"):
            raw = re.sub(rf":{re.escape(var['key'])}(?=[/?#]|$)", str(var.get("value", "")), raw)
    return raw


# -- response handling ----------------------------------------------------


def flatten(record: dict, sep: str = "__", prefix: str = "", depth: int = 3) -> Record:
    """Nested objects become prefixed columns; lists stay as JSON values."""
    out: Record = {}
    for key, value in record.items():
        name = f"{prefix}{sep}{key}" if prefix else str(key)
        if isinstance(value, dict) and depth > 0 and value:
            out.update(flatten(value, sep, name, depth - 1))
        else:
            out[name] = value
    return out


def records_path(obj: Any) -> str | None:
    """Dotted path of the list of rows in a response, when it isn't the whole response."""
    if isinstance(obj, XmlDocument):
        return obj.rows_path()
    if not isinstance(obj, dict):
        return None
    for key in _RECORD_KEYS:
        if isinstance(obj.get(key), list):
            return key
    lists = [k for k, v in obj.items() if isinstance(v, list) and v and all(isinstance(x, dict) for x in v)]
    if len(lists) == 1:
        return lists[0]
    for key in _RECORD_KEYS + ("_embedded",):  # one level down, e.g. {"data": {"items": [...]}}, or HAL's
        found = records_path(obj.get(key))
        if found:
            return f"{key}.{found}"
    return None


def _find_records(obj: dict) -> Any:
    path = records_path(obj)
    return dig(obj, path) if path else obj


def dig(payload: Any, path: str) -> Any:
    """Follow a dotted path like "data.items" or "results.0.id" into a JSON payload.

    A key that itself contains dots (OData's "@odata.nextLink") is matched whole first.
    """
    if isinstance(payload, dict) and path in payload:
        return payload[path]
    head, sep, rest = path.partition(".")
    value = payload[int(head)] if isinstance(payload, list) else payload[head]
    return dig(value, rest) if sep else value


def extract_records(payload: Any, path: str | None = None) -> list[Record]:
    xml = isinstance(payload, XmlDocument)
    if path:
        try:
            payload = dig(payload, path)
        except (KeyError, IndexError, TypeError, ValueError):
            if xml:  # XML leaves out what it has nothing for: no rows today
                return []
            raise
    elif isinstance(payload, dict):
        payload = _find_records(payload)
    if xml and isinstance(payload, list):
        payload = [x for x in payload if x is not None]  # an empty element is no row
    if payload is None or payload == {}:
        return []
    if isinstance(payload, dict):
        records = [flatten(payload)]
    elif isinstance(payload, list):
        records = [flatten(x) if isinstance(x, dict) else {"value": x} for x in payload]
    else:
        records = [{"value": payload}]
    return type_columns(records) if xml else records


def parse_response(response: httpx.Response) -> Any:
    content_type = response.headers.get("content-type", "")
    if "csv" in content_type:
        return list(csv.DictReader(io.StringIO(response.text)))
    if "xml" in content_type or response.content.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<?xml"):
        try:
            return parse_xml(response.content)
        except ValueError:
            pass
    try:
        return response.json()
    except ValueError:
        return response.text


# -- pagination -----------------------------------------------------------

DEFAULT_MAX_PAGES = 1000

# Options per strategy (name -> type), and the defaults filled in for them.
_PAGINATION_OPTIONS: dict[str, dict[str, type]] = {
    "page": {"param": str, "start": int, "size_param": str, "size": int},
    "offset": {"offset_param": str, "limit_param": str, "limit": int, "start": int},
    "cursor": {"cursor_path": str, "param": str, "page_size": int},
    "next_link": {"next_path": str, "page_size": int},  # page_size: the API's fixed rows per page, if known
}
_PAGINATION_DEFAULTS: dict[str, dict[str, Any]] = {
    "page": {"param": "page", "start": 1},
    "offset": {"offset_param": "offset", "limit_param": "limit", "start": 0},
    "cursor": {"param": "cursor"},
    "next_link": {},
}
_PAGINATION_REQUIRED = {"offset": ("limit",), "cursor": ("cursor_path",)}


def pagination_settings(spec: dict) -> dict:
    """Validate one request's pagination config and fill in its defaults.

    page:      param="page", start=1, size_param, size. Stops on an empty page,
               or a short one when `size` is known.
    offset:    offset_param="offset", limit_param="limit", limit (required),
               start=0. Advances by the rows received; stops on a short page.
    cursor:    cursor_path (required, dotted path to the next cursor in the
               response), param="cursor". Stops when the cursor is empty.
    next_link: next_path (optional dotted path to the next page's URL, or to a
               {"href": ...} object); an RFC 5988 `Link: <...>; rel="next"`
               header is always honored. Relative links are resolved.
    cursor and next_link also take page_size, the API's fixed rows per page:
    a page with fewer rows is the last, whatever cursor or link it carries.
    All take max_pages (default 1000). Parameters are sent in the query string.
    """
    kind = spec.get("type")
    if kind not in _PAGINATION_OPTIONS:
        raise ValueError(f"pagination type must be one of {', '.join(_PAGINATION_OPTIONS)}; got {kind!r}")
    options = {**_PAGINATION_OPTIONS[kind], "max_pages": int}
    unknown = sorted(set(spec) - set(options) - {"type"})
    if unknown:
        raise ValueError(f"unknown {kind} pagination option(s): {', '.join(unknown)} (expected {', '.join(options)})")
    out: dict[str, Any] = {"type": kind, "max_pages": DEFAULT_MAX_PAGES, **_PAGINATION_DEFAULTS[kind]}
    for name, value in spec.items():
        if name == "type":
            continue
        try:
            out[name] = options[name](value)
        except (TypeError, ValueError):
            raise ValueError(f"pagination option {name} must be {options[name].__name__}, got {value!r}") from None
    missing = [name for name in _PAGINATION_REQUIRED.get(kind, ()) if name not in out]
    if missing:
        raise ValueError(f"{kind} pagination needs {', '.join(missing)}")
    if "size_param" in out and "size" not in out:
        raise ValueError("page pagination with size_param also needs size")
    if out["max_pages"] < 1 or out.get("size", 1) < 1 or out.get("limit", 1) < 1 or out.get("page_size", 1) < 1:
        raise ValueError("max_pages, size, limit and page_size must be at least 1")
    return out


def parse_pagination_option(text: str) -> tuple[str, dict]:
    """Parse the CLI form `Request key=type[,option=value,...]`."""
    key, sep, rest = text.partition("=")
    kind, *options = rest.split(",")
    if not sep or not key or not kind:
        raise ValueError(f"expected 'Request key=type[,option=value,...]', got {text!r}")
    spec: dict[str, Any] = {"type": kind.strip()}
    for option in options:
        name, sep, value = option.partition("=")
        if not sep:
            raise ValueError(f"pagination option must look like name=value, got {option!r}")
        spec[name.strip()] = value.strip()
    return key, pagination_settings(spec)


def _with_params(built: httpx.Request, params: dict[str | None, Any]) -> httpx.Request:
    """A copy of `built` with query parameters set (None names and values are skipped)."""
    url = built.url
    for name, value in params.items():
        if name is not None and value is not None:
            url = url.copy_set_param(name, str(value))
    return httpx.Request(
        built.method, url, headers=built.headers, content=built.content or None, extensions=built.extensions
    )


def _next_link(response: httpx.Response, payload: Any, next_path: str | None) -> str | None:
    url = None
    if next_path:
        try:
            url = dig(payload, next_path)
        except (KeyError, IndexError, TypeError, ValueError):
            pass
    if isinstance(url, dict):  # HAL style: "next": {"href": "..."}
        url = url.get("href")
    if not isinstance(url, str) or not url:
        url = response.links.get("next", {}).get("url")
    return str(response.url.join(url)) if url else None  # next links may be relative


# -- connector ------------------------------------------------------------


class PostmanConnector(Connector):
    type = "postman"

    def __init__(self, config: dict, client: httpx.Client | None = None, network: Network | None = None):
        super().__init__(config)
        self.collection = unwrap_collection(config["collection"])
        environment = config.get("environment")
        self.environment = unwrap_environment(environment) if environment else None
        self.variables = build_variables(self.collection, self.environment, config.get("variables"))
        self.requests = {r.key: r for r in iter_requests(self.collection)}
        self.allowed_methods = {"GET", *(m.upper() for m in config.get("allow_methods", []))}
        self.pagination: dict[str, dict] = {}
        for key, spec in (config.get("pagination") or {}).items():
            try:
                self.pagination[key] = pagination_settings(spec)
            except ValueError as exc:
                raise ValueError(f"pagination for {key!r}: {exc}") from None
        self._client = client or (network or Network()).http_client(
            timeout=config.get("timeout", 30), follow_redirects=True,
            mounts=mounts(config["client_cert"]) if config.get("client_cert") else None,
        )

    def close(self) -> None:
        self._client.close()

    def origin(self, key: str) -> str:
        """The request's endpoint: resolved URL without its query string, which may hold keys."""
        request = self.requests.get(key)
        if request is None:
            return key
        url = resolve(raw_url(request.url), self.variables)
        if "://" not in url:
            url = "http://" + url
        return str(httpx.URL(url).copy_with(query=None, fragment=None))

    def test(self) -> None:
        if not self.requests:
            raise ValueError("collection contains no requests")
        unknown = [key for key in self.pagination if key not in self.requests]
        if unknown:
            raise ValueError(f"pagination configured for unknown request(s): {', '.join(unknown)}")
        # Resolving every request surfaces missing variables without sending anything.
        for request in self.requests.values():
            self._build(request)

    def discover(self) -> list[DatasetInfo]:
        probe = self.config.get("probe", True)
        datasets = []
        for request in self.requests.values():
            readable = request.method in self.allowed_methods
            info = DatasetInfo(
                key=request.key,
                name=sanitize(request.key),
                kind="api",
                readable=readable,
                detail={"method": request.method, "url": raw_url(request.url)},
            )
            paginated = request.key in self.pagination
            if paginated:
                info.detail["pagination"] = self.pagination[request.key]["type"]
            if probe and readable:
                try:
                    records = self.fetch(request.key)  # first page only
                    info.row_count = None if paginated else len(records)
                    info.columns = [ColumnInfo(n, k or "unknown") for n, k in infer_columns(records).items()]
                except Exception as exc:  # report it in the catalog; keep discovering
                    info.detail["probe_error"] = f"{type(exc).__name__}: {exc}"
            datasets.append(info)
        return datasets

    resumable = True  # read() can carry on from where a failed load stopped (see eyetable.resume)

    def read(self, key: str, batch_size: int = 1000, resume: dict | None = None) -> Iterator[list[Record]]:
        """Records in batches, page by page; with `resume` (a state from eyetable.resume.mark),
        carry on from that page instead of the first."""
        for records in self.pages(key, resume):  # stream page by page; nothing is buffered
            for start in range(0, len(records), batch_size):
                yield records[start : start + batch_size]

    def fetch(self, key: str) -> list[Record]:
        """The records of the first response only."""
        return next(self.pages(key), [])

    def pages(self, key: str, resume: dict | None = None) -> Iterator[list[Record]]:
        """Send a request and yield the records of each page it paginates through."""
        yield from self._pages(self._readable(key), self.pagination.get(key), (resume or {}).get("page"))

    def _readable(self, key: str) -> PostmanRequest:
        request = self.requests.get(key)
        if request is None:
            raise KeyError(f"no request {key!r} in collection")
        if request.method not in self.allowed_methods:
            raise UnsupportedRequestError(
                f"{request.method} {key!r} is not read by default; add it to allow_methods to ingest it"
            )
        return request

    def _pages(self, request: PostmanRequest, paging: dict | None, resume_page: dict | None = None,
               base: dict | None = None) -> Iterator[list[Record]]:
        """Yield each page's records. After each page has been passed on (and so written), mark
        where the next page starts (eyetable.resume), with `base` (a statement) around it;
        `resume_page` starts from such a mark instead of the first page."""
        from eyetable import resume as resuming

        def mark(page: dict) -> None:
            resuming.mark({**(base or {}), "page": page})

        key = request.key
        path = (self.config.get("records_path") or {}).get(key)
        built = self._build(request)
        if resume_page and resume_page.get("done"):
            return  # every page of this request was in already
        if paging is None:
            yield extract_records(parse_response(self._send(built)), path)
            mark({"done": True, "number": 2})
            return

        kind = paging["type"]
        position = paging.get("start", 0)  # page number or row offset
        if resume_page and resume_page.get("position") is not None:
            position = resume_page["position"]
        if kind == "page":
            built = _with_params(built, {paging["param"]: position, paging.get("size_param"): paging.get("size")})
        elif kind == "offset":
            built = _with_params(built, {paging["offset_param"]: position, paging["limit_param"]: paging["limit"]})
        elif resume_page and kind == "cursor" and resume_page.get("cursor") is not None:
            built = _with_params(built, {paging["param"]: resume_page["cursor"]})
        elif resume_page and resume_page.get("url"):
            built = self._follow(request, built, resume_page["url"])
        followed: set[str] = set()  # cursors / next URLs already used, to stop on loops
        previous: list[Record] | None = None
        count = (resume_page or {}).get("number", 1) - 1
        while True:
            response = self._send(built)
            payload = parse_response(response)
            records = extract_records(payload, path)
            if records == previous:  # the API ignored the paging parameter
                mark({"done": True, "number": count + 1})
                return
            if records:
                yield records
            previous = records
            count += 1

            if kind in ("page", "offset"):
                size = paging.get("size") if kind == "page" else paging["limit"]
                if not records or (size and len(records) < size):
                    mark({"done": True, "number": count + 1})
                    return
                position += 1 if kind == "page" else len(records)
                param = paging["param"] if kind == "page" else paging["offset_param"]
                built = _with_params(built, {param: position})
                mark({"number": count + 1, "position": position})
            elif not records or (paging.get("page_size") and len(records) < paging["page_size"]):
                mark({"done": True, "number": count + 1})
                return  # a short (or empty) page is the last one, whatever links it carries
            elif kind == "cursor":
                try:
                    cursor = dig(payload, paging["cursor_path"])
                except (KeyError, IndexError, TypeError, ValueError):
                    cursor = None
                if cursor is None or cursor is False or cursor == "" or str(cursor) in followed:
                    mark({"done": True, "number": count + 1})
                    return
                followed.add(str(cursor))
                built = _with_params(built, {paging["param"]: cursor})
                mark({"number": count + 1, "cursor": cursor})
            else:
                url = _next_link(response, payload, paging.get("next_path"))
                if url is None or url in followed:
                    mark({"done": True, "number": count + 1})
                    return
                followed.add(url)
                built = self._follow(request, built, url)
                mark({"number": count + 1, "url": url})

            if count >= paging["max_pages"]:
                raise PaginationLimitError(
                    f"{key!r}: more pages remain after max_pages={paging['max_pages']}; "
                    "raise max_pages in its pagination config"
                )

    def _send(self, built: httpx.Request) -> httpx.Response:
        from eyetable import loadlog

        entry = loadlog.emit("http", f"{built.method} {loadlog.safe_url(built.url)}") if loadlog.active() else None
        started = time.perf_counter()
        response = self._client.send(built)
        if entry is not None:
            entry.update(status=response.status_code, ms=round((time.perf_counter() - started) * 1000, 1),
                         bytes=len(response.content))
        if response.is_error:
            # Not raise_for_status(): its message has the whole URL, and a query string
            # can hold API keys. This message is shown on the page and kept with the run.
            raise httpx.HTTPStatusError(
                f"the API answered {response.status_code} {response.reason_phrase} ({built.url.host}{built.url.path})",
                request=built, response=response,
            )
        return response

    def _follow(self, request: PostmanRequest, built: httpx.Request, url: str) -> httpx.Request:
        """The request for a next-page URL, keeping headers and auth only on the same origin."""
        auth_headers: dict[str, str] = {}
        auth_params: list[tuple[str, str]] = []
        self._apply_auth(request, auth_headers, auth_params)
        target = httpx.URL(url)
        headers = httpx.Headers(built.headers)
        for name in ("host", "content-length"):
            headers.pop(name, None)
        if (target.scheme, target.host, target.port) == (built.url.scheme, built.url.host, built.url.port):
            if auth_params:  # an API key in the query string may not be repeated in the link
                target = target.copy_merge_params(auth_params)
        else:  # like a cross-origin redirect: never hand credentials to another host
            for name in auth_headers:
                headers.pop(name, None)
        return self._client.build_request(built.method, target, headers=headers, content=built.content or None)

    def _build(self, request: PostmanRequest) -> httpx.Request:
        v = self.variables
        url = resolve(raw_url(request.url), v)
        if "://" not in url:
            url = "http://" + url
        headers = {k: resolve(val, v) for k, val in _pairs(request.headers)}
        params: list[tuple[str, str]] = []
        kwargs: dict[str, Any] = {}

        body = request.body or {}
        mode = body.get("mode")
        if mode == "raw" and body.get("raw"):
            kwargs["content"] = resolve(body["raw"], v).encode()
            language = body.get("options", {}).get("raw", {}).get("language")
            if language == "json" and not any(h.lower() == "content-type" for h in headers):
                headers["Content-Type"] = "application/json"
        elif mode == "urlencoded":
            kwargs["data"] = {k: resolve(val, v) for k, val in _pairs(body.get("urlencoded"))}
        elif mode == "formdata":
            fields = body.get("formdata") or []
            if any(f.get("type") == "file" and not f.get("disabled") for f in fields):
                raise UnsupportedRequestError(f"{request.key!r}: file uploads are not supported")
            kwargs["data"] = {k: resolve(val, v) for k, val in _pairs(fields)}
        elif mode == "graphql":
            gql = body.get("graphql") or {}
            variables = gql.get("variables") or "{}"
            if not isinstance(variables, str):
                variables = json.dumps(variables)
            kwargs["content"] = (
                '{"query": %s, "variables": %s}'
                % (json.dumps(resolve(gql.get("query", ""), v)), resolve(variables, v) or "{}")
            ).encode()
            headers.setdefault("Content-Type", "application/json")

        self._apply_auth(request, headers, params)
        built = self._client.build_request(request.method, url, headers=headers, **kwargs)
        if params:
            built.url = built.url.copy_merge_params(params)
        return built

    def _apply_auth(self, request: PostmanRequest, headers: dict, params: list) -> None:
        auth = request.auth
        if not auth or auth.get("type") in (None, "noauth"):
            return
        kind = auth["type"]
        values = {e["key"]: resolve(str(e.get("value", "")), self.variables) for e in auth.get(kind, []) or []}
        if kind == "bearer":
            headers["Authorization"] = f"Bearer {values.get('token', '')}"
        elif kind == "basic":
            pair = f"{values.get('username', '')}:{values.get('password', '')}".encode()
            headers["Authorization"] = "Basic " + base64.b64encode(pair).decode()
        elif kind == "apikey":
            name, value = values.get("key", "X-API-Key"), values.get("value", "")
            if values.get("in") == "query":
                params.append((name, value))
            else:
                headers[name] = value
        elif kind == "oauth2" and values.get("accessToken"):
            token = values["accessToken"]
            if values.get("addTokenTo") == "queryParams":
                params.append(("access_token", token))
            else:
                headers["Authorization"] = f"{values.get('headerPrefix') or 'Bearer'} {token}".strip()
        else:
            raise UnsupportedRequestError(f"{request.key!r}: Postman auth type {kind!r} is not supported")


# -- import ---------------------------------------------------------------


def import_postman(
    source: str,
    collection: dict,
    environment: dict | None = None,
    variables: dict | None = None,
) -> tuple[dict, list[str]]:
    """Build a source config from Postman exports.

    Environment values Postman marks as secret are swapped for `${...}`
    references so they are never written to the core database. Returns the
    config and the environment variable names the caller must set.
    """
    collection = unwrap_collection(collection)
    secret_names: list[str] = []
    if environment is not None:
        environment = unwrap_environment(environment)
        values = []
        for var in environment["values"]:
            var = dict(var)
            if var.get("type") == "secret":
                env_name = f"EYETABLE_{source}_{sanitize(var['key'])}".upper()
                var["value"] = env_ref(env_name)
                secret_names.append(env_name)
            values.append(var)
        environment = {**environment, "values": values}
    config = {"collection": collection, "environment": environment, "variables": variables or {}}
    return config, secret_names
