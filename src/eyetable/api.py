"""HTTP API for the eyetable web pages: `eyetable serve`.

Every /api route except /api/health needs `Authorization: Bearer <token>`,
where the token is EYETABLE_API_TOKEN. The pages may be served from GitHub
Pages (another origin), so CORS is open to EYETABLE_CORS_ORIGINS and the
browser's private-network preflight is answered for http://localhost use.

The API can be exposed to the internet (e.g. through a Cloudflare tunnel), so
each client IP is rate limited, and an IP that keeps sending wrong tokens is
locked out for a while.
"""

import base64
import datetime as dt
import decimal
import json
import logging
import os
import re
import secrets
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Literal

import sqlglot
from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.cors import CORSMiddleware
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from eyetable import __version__
from eyetable.connectors.file import DATASET_KEY
from eyetable.engine import SINGLE_TABLE_TYPES, Engine
from eyetable.gsheets import SheetError, fetch_workbook, fetch_workbook_signed_in
from eyetable.identifiers import SOURCE_NAME, normalize_tag, table_name
from eyetable.query import MAX_LIMIT, QueryError, QueryRunner
from eyetable import audit, billing, cubes, dbconnect, entra, exports, filesets, hooks, jumpbox, keys, lineage, mcp, modeling, odata, promote, saved, targets
from eyetable.loadqueue import LoadQueue
from eyetable.curl import auth_scheme, build_collection, clean_statements, components, parse_curl, preview_statements, secret_places, stored_request
from eyetable.curl import plan as curl_plan
from eyetable.dynamics import DynamicsConnector, describe as describe_dynamics
from eyetable.google_auth import GoogleAuthError, GoogleConnection
from eyetable import notify
from eyetable.groups import KEEP, GroupRunner
from eyetable import msfiles
from eyetable.signin import SignIn, SignInError
from eyetable import access as access_mod
from eyetable import users as users_mod
from eyetable import passwords
from eyetable.ratelimit import SlidingWindow, client_ip
from eyetable.schedule import ScheduleError, describe, next_runs, normalize
from eyetable.statements import count as statement_count
from eyetable.credentials import ENC_PREFIX, decrypt_secrets, encrypt_secret, env_refs
from eyetable.tls import client_cert, describe as describe_certificate
from eyetable.store import TAG_RUN_GROUP, GroupNotFound
from eyetable.store import DATA_KEY_PREFIX, SourceNotFound

DEFAULT_CORS_ORIGINS = ["https://tootallted.github.io"]
DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024
log = logging.getLogger("eyetable.api")
PAGES_DIR = Path(__file__).resolve().parents[2] / "docs"  # the GitHub Pages site, in a source checkout


class GroupIn(BaseModel):
    name: str = Field(max_length=80)
    members: list[str] = Field(max_length=200)
    schedule: dict[str, Any] | None = None
    enabled: bool = True
    notify: str | None = Field(default=None, max_length=2000)  # emails for each run's result, comma-separated


class NotifyTestIn(BaseModel):
    to: str = Field(min_length=3, max_length=2000)


class ScheduleIn(BaseModel):
    schedule: dict[str, Any]


class DbIn(BaseModel):
    connection: str = Field(min_length=1, max_length=4000)
    jump: str | None = Field(default=None, max_length=40)  # reach the database through this jump box (jumpbox.py)


class DbItem(BaseModel):
    schema_: str = Field(alias="schema", max_length=256)
    name: str = Field(max_length=256)
    kind: str = "table"
    source: str = Field(max_length=63)


class DbLoadIn(DbIn):
    items: list[DbItem] = Field(min_length=1, max_length=500)
    mode: str = "replace"


class TagsIn(BaseModel):
    tags: list[str] = Field(max_length=30)


class StatementsIn(BaseModel):
    """A curl source's set of statements (see eyetable.statements, which checks it)."""
    parts: list[dict[str, Any]] = Field(max_length=20)
    pause_seconds: float = 0
    stop_when_empty: bool = False


class CertificateIn(BaseModel):
    """A client certificate, as Postman's certificate form has it; files are base64."""
    host: str | None = Field(default=None, max_length=255)
    port: int | None = Field(default=None, ge=1, le=65535)
    pfx: str | None = Field(default=None, max_length=300_000)
    crt: str | None = Field(default=None, max_length=300_000)
    key: str | None = Field(default=None, max_length=300_000)
    ca: str | None = Field(default=None, max_length=300_000)
    passphrase: str | None = Field(default=None, max_length=1000)

    def read(self) -> dict[str, Any]:
        def file(value: str | None) -> bytes | None:
            return base64.b64decode(value, validate=True) if value else None

        return client_cert(file(self.pfx), file(self.crt), file(self.key), file(self.ca),
                           self.passphrase, self.host, self.port)


class EntraSignInIn(BaseModel):
    username: str | None = Field(default=None, max_length=320)
    scope: str = Field(max_length=500)
    authority: str = Field(max_length=500)


class TableChoiceIn(BaseModel):
    schema_: str = Field(alias="schema", max_length=256)
    name: str = Field(max_length=256)
    kind: str = "table"


class TablesIn(BaseModel):
    tables: list[TableChoiceIn] = Field(max_length=2000)


class SettingsIn(BaseModel):
    """Changes to a source's connection; what's left out stays as it is."""
    model_config = {"populate_by_name": True}
    connection: str | None = Field(default=None, max_length=8000)  # database: a new connection string
    password: str | None = Field(default=None, max_length=1000)  # database: a new password
    schema_: str | None = Field(default=None, alias="schema", max_length=256)
    table: str | None = Field(default=None, max_length=256)
    command: str | None = Field(default=None, max_length=100_000)  # curl: a whole new command
    secrets: dict[str, str] | None = None  # curl: secret_N -> new value
    use: dict[str, str] | None = None  # "password" or secret_N -> the saved secret to use there
    certificate: CertificateIn | None = None  # curl: a new client certificate
    remove_certificate: bool = False
    folder: str | None = Field(default=None, max_length=1000)  # file: the folder on the server holding its files
    pattern: str | None = Field(default=None, max_length=260)  # file: a file name or pattern (ledger_*.csv); "" = uploads
    name: str | None = Field(default=None, max_length=64)  # a new name for the source (and its table)
    test: bool = True  # check the connection before saving


class CurlIn(BaseModel):
    curl: str = Field(min_length=1, max_length=100_000)
    all_pages: bool = True
    page_size: int | None = Field(default=None, ge=1, le=1_000_000)  # the API's fixed rows per page
    next_field: str | None = Field(default=None, max_length=200)  # where the next-page link is
    records_field: str | None = Field(default=None, max_length=200)  # where the rows are
    certificate: CertificateIn | None = None

    def paging(self) -> dict[str, Any]:
        return {"all_pages": self.all_pages, "page_size": self.page_size,
                "next_field": self.next_field, "records_field": self.records_field}

    def client_certificate(self) -> dict[str, Any] | None:
        return self.certificate.read() if self.certificate else None


class CurlLoadIn(CurlIn):
    name: str = Field(max_length=63)
    mode: str = "replace"


class GoogleCodeIn(BaseModel):
    code: str = Field(min_length=1, max_length=2048)


class KeyIn(BaseModel):
    columns: list[str] = Field(default_factory=list, max_length=8)


class ReloadIn(BaseModel):
    # For a Google Sheet source whose sheet is private (see SheetIn.google_token).
    google_token: str | None = Field(default=None, max_length=4096)
    microsoft_token: str | None = Field(default=None, max_length=16384)  # an Excel / CSV file in OneDrive or SharePoint
    incremental: bool = False  # only the rows past each table's incremental column (incremental.py)
    table: str | None = Field(default=None, max_length=128)  # just this one of a database source's tables


class QueueIn(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    table: str | None = Field(default=None, max_length=128)  # one of a database source's tables
    incremental: bool = False
    google_token: str | None = Field(default=None, max_length=4096)  # a private Google Sheet
    microsoft_token: str | None = Field(default=None, max_length=16384)  # a file in OneDrive or SharePoint


class HiddenIn(BaseModel):
    hidden: bool


class NamingIn(BaseModel):
    name: str | None = Field(default=None, max_length=64)  # the source's new name
    table: str | None = Field(default=None, max_length=200)  # which of its tables to rename (its table name now)
    new_table: str | None = Field(default=None, max_length=200)  # its new name: "table" or "schema.table"


class FilesIn(BaseModel):
    folder: str = Field(max_length=1000)
    pattern: str = Field(max_length=260)


class HistoryIn(BaseModel):
    on: bool


class SplitIn(BaseModel):
    column: str | None = Field(default=None, max_length=128)  # None: read in one query


class IncrementIn(BaseModel):
    column: str = Field(min_length=1, max_length=128)


class SheetIn(BaseModel):
    url: str = Field(max_length=2000)
    mode: str = "replace"
    # A short-lived Google access token from the page's "Sign in with Google", to read
    # private sheets as that person. Used for this request only; never stored or logged.
    google_token: str | None = Field(default=None, max_length=4096)
    # Likewise a Microsoft Graph token from "Sign in with Microsoft", for a OneDrive / SharePoint file.
    microsoft_token: str | None = Field(default=None, max_length=16384)


class SessionIn(BaseModel):
    provider: str = Field(pattern="^(google|microsoft|password)$")
    token: str | None = Field(default=None, min_length=10, max_length=16384)  # Google: an access token; Microsoft: an ID token
    email: str | None = Field(default=None, max_length=254)  # password: the address, the password,
    password: str | None = Field(default=None, max_length=200)  # and, for a temporary one, the new password
    new_password: str | None = Field(default=None, max_length=200)


class ForgotIn(BaseModel):
    email: str = Field(max_length=254)
    page_url: str | None = Field(default=None, max_length=500)


class ResetIn(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    new_password: str = Field(max_length=200)


class PageIn(BaseModel):
    page_url: str | None = Field(default=None, max_length=500)


def sign_ins(body: Any) -> Any:
    """The caller's sign-ins for reading sheets and files: the Google token alone, or both."""
    if body is None:
        return None
    google, microsoft = getattr(body, "google_token", None), getattr(body, "microsoft_token", None)
    return {"google": google, "microsoft": microsoft} if microsoft else google


class QueryIn(BaseModel):
    sql: str = Field(max_length=100_000)
    limit: int = Field(default=1000, ge=1, le=MAX_LIMIT)
    destination: str | None = Field(default=None, max_length=40)  # which database to query (destinations.py)


class SaveObjectIn(BaseModel):
    name: str = Field(max_length=63)
    sql: str = Field(max_length=100_000)
    replace: bool = False


class DeployIn(BaseModel):
    sql: str = Field(max_length=200_000)


class DestinationIn(BaseModel):
    name: str = Field(max_length=40)
    connection: str = Field(default="", max_length=4000)  # blank on a change: keep the stored one
    schema_: str | None = Field(default=None, max_length=63, alias="schema")


class AccessIn(BaseModel):
    model_config = {"populate_by_name": True}
    all: bool = False
    tags: list[str] = Field(default_factory=list, max_length=500)
    except_: list[str] = Field(default_factory=list, alias="except", max_length=500)


class UserIn(BaseModel):
    role: str = Field(max_length=16)
    customers: list[int] = Field(default_factory=list, max_length=500)
    name: str | None = Field(default=None, max_length=200)
    page_url: str | None = Field(default=None, max_length=500)  # the sign-in page, for a new user's email
    # which data they see (access.py): {"all", "tags", "except"}; left out: as it was (a new user: nothing yet)
    access: AccessIn | None = None


class DisableIn(BaseModel):
    disabled: bool


class CustomerIn(BaseModel):
    name: str = Field(max_length=80)


class TenantIn(BaseModel):
    name: str = Field(max_length=80)
    customer: str | None = Field(default=None, max_length=80)  # by name; a new one is added. Left out: the tenant's own name


class TenantChangeIn(BaseModel):
    name: str | None = Field(default=None, max_length=80)
    customer: str | None = Field(default=None, max_length=80)
    paused: bool | None = None
    allow: list[str] | None = Field(default=None, max_length=50)
    folders: list[str] | None = Field(default=None, max_length=50)


class PathIn(BaseModel):
    tenants: list[int] = Field(max_length=20)


class PromoteIn(BaseModel):
    items: list[str] = Field(min_length=1, max_length=5000)
    seen: str = Field(max_length=64)  # the comparison they were picked from
    schedules: bool = True  # new groups' schedules start there, if they're on here
    load: bool = False  # load the promoted sources there straight away


class PlaceIn(BaseModel):
    """Where a source reads in another stage; only what its type has."""
    model_config = {"populate_by_name": True}
    tenant_id: int
    same: bool = False  # exactly as here, its password or keys included
    connection: str | None = Field(default=None, max_length=8000)
    password: str | None = Field(default=None, max_length=1000)
    schema_: str | None = Field(default=None, alias="schema", max_length=256)
    jump: str | None = Field(default=None, max_length=64)
    address: str | None = Field(default=None, max_length=1000)
    secrets: dict[str, str] | None = None  # {where it goes in the request: its value}
    command: str | None = Field(default=None, max_length=100_000)
    folder: str | None = Field(default=None, max_length=1000)
    pattern: str | None = Field(default=None, max_length=260)
    uploads: bool = False
    url: str | None = Field(default=None, max_length=2000)
    tab: str | None = Field(default=None, max_length=200)
    test: bool = True


class BillingIn(BaseModel):
    base: decimal.Decimal | None = Field(default=None, ge=0, le=1_000_000, decimal_places=2)
    included: int | None = Field(default=None, ge=0, le=10_000)
    extra: decimal.Decimal | None = Field(default=None, ge=0, le=1_000_000, decimal_places=2)
    notice_days: int | None = Field(default=None, ge=0, le=730)


class MemberIn(BaseModel):
    tenant_id: int
    role: str = Field(max_length=16)


class MembersIn(BaseModel):
    tenants: list[MemberIn] = Field(max_length=500)


class TokenIn(BaseModel):
    name: str = Field(max_length=80)
    role: str = Field(default="power", max_length=16)


class RouteIn(BaseModel):
    destination: str = Field(max_length=40)


class ModelIn(BaseModel):
    name: str = Field(max_length=63)
    sql: str = Field(min_length=1, max_length=100_000)
    destination: str = Field(default="eyetable", max_length=40)
    replace: bool = False


class ModelMeasureIn(BaseModel):
    field: str = Field(max_length=200)
    agg: str = Field(max_length=20)
    as_: str | None = Field(default=None, alias="as", max_length=200)


class ModelFilterIn(BaseModel):
    field: str = Field(max_length=200)
    op: str = Field(default="=", max_length=12)
    value: Any = None


class ModelOrderIn(BaseModel):
    field: str = Field(max_length=200)
    dir: str = "asc"


class ModelApiIn(BaseModel):
    enabled: bool
    new_key: bool = False  # a new key: the old URL stops working
    # what the API returns, as picked in the model window: grouped by these, with these aggregates
    dimensions: list[str] | None = Field(default=None, max_length=50)
    measures: list["ModelMeasureIn"] | None = Field(default=None, max_length=50)


class SecretOriginIn(BaseModel):
    kind: Literal["source", "destination"]
    name: str = Field(max_length=64)
    place: str = Field(max_length=40)


class SavedSecretIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    value: str | None = Field(default=None, max_length=20_000)
    note: str | None = Field(default=None, max_length=200)
    expires_on: dt.date | None = None
    origin: SecretOriginIn | None = None  # take the one a source keeps now, for it and all with the same one


class SavedSecretChangeIn(BaseModel):
    value: str | None = Field(default=None, max_length=20_000)  # blank keeps it
    note: str | None = Field(default=None, max_length=200)
    expires_on: dt.date | None = None


class DataKeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class ModelFastIn(BaseModel):
    enabled: bool | None = None
    keep: list[str] | None = Field(default=None, max_length=20)  # columns to keep totals by, besides those eyetable picks


class ModelLimitsIn(BaseModel):
    fields: list[str] = Field(default_factory=list, max_length=8)  # the columns people's row limits go by; none: no limits


class ModelRulesIn(BaseModel):
    # each: a column -> the values they see (null among them: blank), or null for every value. A row is seen
    # if any one of these lets it through
    rules: list[dict[str, list[str | int | float | bool | None] | None]] = Field(default_factory=list, max_length=50)


class ModelQueryIn(BaseModel):
    dimensions: list[str] = Field(default_factory=list, max_length=50)
    measures: list[ModelMeasureIn] = Field(default_factory=list, max_length=50)
    filters: list[ModelFilterIn] = Field(default_factory=list, max_length=50)
    order: list[ModelOrderIn] = Field(default_factory=list, max_length=10)
    limit: int = 1000


class JumpIn(BaseModel):
    name: str = Field(default="", max_length=40)
    host: str = Field(max_length=255)
    port: int = 22
    username: str = Field(max_length=128)


class JumpTestIn(BaseModel):
    host: str | None = Field(default=None, max_length=255)  # also check the jump box can reach this
    port: int | None = None


class JumpTrustIn(BaseModel):
    fingerprint: str = Field(max_length=100)


class SourceJumpIn(BaseModel):
    jump: str | None = Field(default=None, max_length=40)  # None: connect directly


class DestinationTestIn(BaseModel):
    id: str | None = Field(default=None, max_length=40)
    connection: str = Field(default="", max_length=4000)
    schema_: str | None = Field(default=None, max_length=63, alias="schema")


def _json_safe(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return value


def create_app(
    engine: Engine,
    token: str,
    cors_origins: list[str] | None = None,
    max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    pages_dir: Path | None = PAGES_DIR,
    requests_per_minute: int = 240,
    uploads_per_hour: int = 120,
    auth_failures_per_15_minutes: int = 10,
    query_runner: QueryRunner | None = None,
    group_runner: GroupRunner | None = None,
    google: GoogleConnection | None = None,
    curl_client: Any = None,
    sheet_fetch: Callable[[str, str | None], Any] | None = None,
    hook_key: str | None = None,
    signin: SignIn | None = None,
    author: Any = None,
    tenant: Any = None,
) -> FastAPI:
    """One eyetable: its API and pages, over `engine`'s store. `tenant` (tenants.TenantLink) makes it one of
    several in this server: its people are its part of the shared directory, and the front door
    (tenants.FrontDoor) sends it only the requests that are its own."""
    if not token:
        raise ValueError("an API token is required")
    store = engine.store
    queries = query_runner or QueryRunner(store)
    google = google or GoogleConnection(store, None, None, None)
    signin = signin or SignIn(token)  # with no users yet, only the API token gets in
    directory = users_mod.Directory(store, tenant.people if tenant else None)
    if signin.directory is None:
        signin.directory = directory  # who may sign in, and their role: the users table
    # Signing in happens before anyone knows which tenant it's for, so it asks the whole directory
    front = tenant.front if tenant else signin
    if sheet_fetch is None:
        def sheet_fetch(url: str, google_token: Any = None):
            # `google_token`: the caller's Google token, or {"google": ..., "microsoft": ...} (sign_ins)
            tokens = google_token if isinstance(google_token, dict) else {"google": google_token}
            if msfiles.is_microsoft_url(url):
                return msfiles.fetch_workbook(url, tokens.get("microsoft"), max_bytes=max_upload_bytes)
            google_token = tokens.get("google")
            # Whose eyes read the sheet: the person using the page (their token), else the
            # Google account connected for scheduled runs, else nobody (link-shared only).
            if not google_token and google.is_connected():
                try:
                    google_token = google.access_token()
                except GoogleAuthError as exc:
                    raise SheetError(f"the Google account connected for scheduled runs can't be used: {exc}",
                                     needs_sign_in=True) from None
            if google_token:
                return fetch_workbook_signed_in(url, google_token, max_bytes=max_upload_bytes)
            return fetch_workbook(url, max_bytes=max_upload_bytes)
    app = FastAPI(title="eyetable", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json")
    load_queue = LoadQueue(engine, sheet_fetch)
    app.state.load_queue = load_queue

    requests_limit = SlidingWindow(requests_per_minute, 60)
    uploads_limit = SlidingWindow(uploads_per_hour, 3600)
    auth_failures = SlidingWindow(auth_failures_per_15_minutes, 900)

    def too_many(wait: float, what: str) -> JSONResponse:
        seconds = max(int(wait) + 1, 1)
        return JSONResponse(
            {"detail": f"too many {what}; try again in {seconds} s"},
            status_code=429,
            headers={"Retry-After": str(seconds)},
        )

    # Added before CORS so CORS ends up outermost and 429s still carry CORS headers.
    def logged(who: str | None, change: dict[str, Any]) -> None:
        """Add a change to the log. If that fails, the change itself still stands, and the server's log says so."""
        try:
            # what's done to tenants is in the home log, whichever one is on screen: a tenant reads its own log
            (tenant.server.home.state.store if change.get("home") and tenant else store).add_audit(who or "API token", change["action"], change.get("was"), change.get("sql"))
        except Exception:
            log.exception("couldn't add to the change log: %s", change["action"])

    @app.middleware("http")
    async def limit_and_harden(request: Request, call_next):
        ip = client_ip(request)
        refused = getattr(request.state, "refused", None)  # by the front door; answered here, with CORS headers
        if request.url.path.startswith("/api/") or request.url.path == "/hook":
            wait = auth_failures.blocked(ip)
            if wait and request.method != "OPTIONS":
                return too_many(wait, "failed sign-in attempts")
            wait = requests_limit.hit(ip)
            if wait:
                return too_many(wait, "requests")
            loads = request.url.path.endswith(("/uploads", "/reload", "/run")) or request.url.path in ("/api/gsheets", "/api/curl", "/api/db/load")
            if request.method == "POST" and loads:
                wait = uploads_limit.hit(ip)
                if wait:
                    return too_many(wait, "uploads")
        try:
            response = JSONResponse({"detail": refused[1]}, status_code=refused[0]) if refused and request.method != "OPTIONS" \
                else await call_next(request)
        except Exception as exc:
            # Answered here, inside CORS: a crash that reaches the server's own 500
            # has no CORS headers, and the page can only say the API is unreachable.
            log.exception("%s %s failed", request.method, request.url.path)
            request.state.change = None
            response = JSONResponse({"detail": f"eyetable hit an unexpected error ({type(exc).__name__}); "
                                               "its log has the details"}, status_code=500)
        change = getattr(request.state, "change", None)
        if change and response.status_code < 400:
            await run_in_threadpool(logged, getattr(request.state, "user", None), change)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins if cors_origins is not None else DEFAULT_CORS_ORIGINS,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type", "X-Hook-Key", "X-Eyetable-Tenant"],
        allow_private_network=True,  # Chrome asks before a public https page may call http://localhost
    )

    bearer = HTTPBearer(auto_error=False)

    def authorized(
        request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]
    ) -> None:
        given = credentials.credentials if credentials else ""
        if given and secrets.compare_digest(given.encode(), token.encode()):
            request.state.user = None  # the API token: no one in particular, with an admin's rights
            request.state.role = "admin"
            request.state.scope = None
            return
        own = tenant.token(given) if tenant and given else None
        if own:  # one of this tenant's API tokens, with the role it was made for
            request.state.user, request.state.role, request.state.scope = f"API token: {own['name']}", own["role"], None
            refused = users_mod.allowed_for(own["role"], request.method, request.url.path)
            if refused:
                raise HTTPException(403, refused)
            return
        person = signin.check_session(given) if given else None
        if person is None:
            auth_failures.hit(client_ip(request))
            raise HTTPException(401, "missing or wrong API token, or your sign-in has ended",
                                headers={"WWW-Authenticate": "Bearer"})
        request.state.user = person.email
        request.state.role = signin.role_of(person.email)  # read afresh: a change of role applies at once
        refused = users_mod.allowed_for(request.state.role, request.method, request.url.path)
        if refused:
            raise HTTPException(403, refused)
        access = directory.access_of(person.email, request.state.role)
        request.state.scope = access_mod.Scope(store, access) if access.limited else None
        if access.limited:
            limit(request)

    def scope_of(request: Request) -> access_mod.Scope | None:
        """What the person sees, if that isn't everything (None: everything)."""
        return getattr(request.state, "scope", None)

    def limit(request: Request) -> None:
        """Refuse someone limited what they don't see: as if it weren't there."""
        path = getattr(request.scope.get("route"), "path", "")
        about = access_mod.LIMITED_ROUTES.get((request.method, path))
        if about == "open":
            return
        if about is None:
            raise HTTPException(403, "that isn't available to someone who sees only some of the data; ask a power user or an admin")
        value = str(next(iter(request.path_params.values()), ""))
        if not in_scope(request, about, value):
            if path.endswith("/uploads"):  # it may be a new source, which would have no tag to be seen by
                raise HTTPException(403, "you can load files into the sources you see; ask a power user to add another")
            raise HTTPException(404, f"there's no {about.replace('-', ' ')} {value!r}")

    def in_scope(request: Request, about: str, value: str) -> bool:
        scope = scope_of(request)
        if about == "source":
            return scope.source(value)
        if about == "table":
            return scope.table(value)
        if about == "tag":
            tagged = store.sources_with_tag(value.strip().lstrip("#").lower())
            return bool(tagged) and all(map(scope.source, tagged))
        if about == "group":
            try:
                return sees_members(scope, store.get_group(int(value)).members)
            except (GroupNotFound, ValueError):
                return False
        if about == "group-run":
            try:
                run = store.get_group_run(int(value))
            except (LookupError, ValueError):
                return False
            started = in_scope(request, "group", str(run.group_id)) if run.group_id != TAG_RUN_GROUP \
                else any(r.id == run.id and in_scope(request, "tag", t) for t, r in store.last_tag_runs().items())
            return started and bool(runs_seen([run], scope))
        if about == "job":
            with jobs_lock:
                return (jobs.get(value) or {}).get("by") == user_of(request)
        if about == "queue":
            return any(i["id"] == value and scope.source(i["source"]) for i in load_queue.list())
        if about == "model":
            row = store.get_model(value.strip().lower())
            return row is not None and (sees_model(scope, row.sql, row.destination)
                                        or request.method != "DELETE" and bool(limits_of(request, row)))
        if about == "object":
            return f"{queries.views_schema}.{value}" in queries.readable(scope.tables())
        return False

    def sees_members(scope: access_mod.Scope, members: list[str]) -> bool:
        """Whether every source a group loads is seen (one that loads nothing now isn't)."""
        sources, empty = groups.resolve(members)
        return bool(sources) and not empty and all(map(scope.source, sources))

    def sees_model(scope: access_mod.Scope, sql: str, destination: str) -> bool:
        """Whether every table a model names, anywhere in its SQL, is seen."""
        dialect, real, _ = model_db(destination)
        try:
            refs = [real(r) for r in modeling.table_refs(sql, dialect)]
        except modeling.ModelError:
            return False
        if destination != "eyetable":
            return bool(refs) and all(scope.table(r, destination) for r in refs)
        return bool(refs) and set(refs) <= queries.readable(scope.tables())

    def limits_of(request: Request, row: Any) -> list[dict[str, Any]] | None:
        """The rows of a model someone sees (modeling.conditions): None for all of them. A model with row limits
        shows nothing to anyone but power users until they're given some."""
        if not row.limit_by or users_mod.is_power(getattr(request.state, "role", None)):
            return None
        given = store.model_rules(row.name).get((user_of(request) or "").lower()) or []
        return [{f: rule[f] for f in row.limit_by} for rule in given if set(row.limit_by) <= set(rule)]

    def sees_all_tables(request: Request, row: Any) -> bool:
        """Whether someone sees a model's tables themselves, not just the rows they were given of it."""
        return scope_of(request) is None or sees_model(scope_of(request), row.sql, row.destination)

    def power_only(request: Request, what: str) -> None:
        """Refuse a developer, for what depends on more than the address (users.POWER_ONLY has the rest)."""
        if not users_mod.is_power(getattr(request.state, "role", None)):
            raise HTTPException(403, users_mod.needs_power(what))

    def user_of(request: Request) -> str | None:
        return getattr(request.state, "user", None)

    @app.get("/api/signin")
    def signin_options() -> dict[str, Any]:
        """Whether the page may offer signing in with Google or Microsoft (nothing here is secret)."""
        return front.options()

    @app.post("/api/session")
    def start_session(body: SessionIn, request: Request) -> dict[str, Any]:
        """Sign in with a Google access token or a Microsoft ID token; someone on the allow list gets a
        session token to use in place of the API token."""
        try:
            if body.provider == "password":
                out = front.sign_in_password(body.email or "", body.password or "", body.new_password)
            elif not body.token:
                raise SignInError("no sign-in token was sent", 400)
            else:
                out = front.sign_in(body.provider, body.token)
            request.state.user = out.get("email")
            request.state.change = {"action": f"Signed in with {'a password' if body.provider == 'password' else body.provider.capitalize()}"
                                              + (", choosing a new one" if body.new_password else "")}
            return out
        except SignInError as exc:
            if body.provider == "password" and exc.status in (401, 403) and front.directory.people.get_user_role((body.email or "").strip().lower()):
                logged(body.email.strip().lower(), {"action": "Sign-in with a password was refused"})
            if exc.status in (401, 403):
                auth_failures.hit(client_ip(request))
            raise HTTPException(exc.status, str(exc)) from None

    # -- passwords (passwords.py): forgot, reset, and the emails --------------------------

    def page_url_of(request: Request, given: str | None) -> str:
        own = f"{request.url.scheme}://{request.url.netloc}"
        return passwords.safe_page_url(given, cors_origins if cors_origins is not None else DEFAULT_CORS_ORIGINS, own)

    def send_mail(to: str, message: tuple[str, str, str]) -> None:
        mailer = getattr(groups, "mailer", None)
        if mailer is None:
            raise HTTPException(503, "email isn't set up on the eyetable server (EYETABLE_SMTP_ in .env)")
        try:
            mailer.send([to], *message)
        except Exception as exc:
            from eyetable.notify import describe_error

            raise HTTPException(502, "the email couldn't be sent: " + describe_error(exc)) from None

    recent_resets: dict[str, float] = {}

    @app.post("/api/password/forgot")
    def forgot_password(body: ForgotIn, request: Request) -> dict[str, Any]:
        """Email a one-time link to choose a new password. The answer is the same whether or not the
        address is a user's."""
        import time as _time

        email = body.email.strip().lower()
        reply = {"sent": True, "message": f"If {email} is an eyetable user, a link to choose a new password is on its way."}
        if _time.monotonic() - recent_resets.get(email, -1e9) < 60:  # at most one a minute per address
            return reply
        recent_resets[email] = _time.monotonic()
        people = front.directory.people
        if people.get_user_role(email) is None:  # not a user, or disabled: nothing is sent
            return reply
        token_, hashed = passwords.new_reset_token()
        people.add_password_reset(hashed, email, dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=passwords.RESET_MINUTES))
        send_mail(email, passwords.reset_email(page_url_of(request, body.page_url), token_, email))
        return reply

    @app.post("/api/password/reset")
    def reset_password(body: ResetIn, request: Request) -> dict[str, Any]:
        """Choose a new password with a reset link's token, and sign in."""
        people = front.directory.people
        email = people.use_password_reset(passwords.token_hash(body.token))
        if email is None:
            auth_failures.hit(client_ip(request))
            raise HTTPException(400, "this link has expired or was already used; ask for a new one with Forgot password")
        try:
            passwords.check_rules(body.new_password, email)
        except passwords.PasswordError as exc:
            raise HTTPException(400, str(exc)) from None
        if people.get_user_role(email) is None:
            raise HTTPException(403, f"{email} can't sign in at the moment; ask an admin")
        people.set_password(email, passwords.hash_password(body.new_password), False)
        request.state.user, request.state.change = email, {"action": "Chose a new password with an emailed link"}
        return front.sign_in_password(email, body.new_password)

    def give_temporary_password(email: str, request: Request, page_url: str | None, reset: bool) -> dict[str, Any]:
        """A new temporary password for the user, emailed to them; if email can't be sent, the admin
        is given it to pass on."""
        temp = passwords.temporary_password()
        directory.people.set_password(email, passwords.hash_password(temp), True)
        try:
            send_mail(email, passwords.welcome_email(email, temp, page_url_of(request, page_url), reset=reset))
            return {"emailed": True}
        except HTTPException as exc:
            return {"emailed": False, "why": exc.detail, "temporary_password": temp}

    @app.get("/api/session")
    def who_am_i(request: Request,
                 credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> dict[str, Any]:
        """Who the caller is: a signed-in person, or the API token."""
        authorized(request, credentials)
        person = signin.check_session(credentials.credentials)
        me = directory.user(person.email) if person else None
        return {"email": person.email if person else None, "provider": person.provider if person else "token",
                "name": person.name if person else None, "role": request.state.role,
                "role_name": users_mod.ROLE_NAMES.get(request.state.role),
                "limited": scope_of(request) is not None,
                "sees": scope_of(request).access.describe() if scope_of(request) else "everything",
                "sees_nothing": bool(scope_of(request) and scope_of(request).access.nothing),
                "customers": [c for c in directory.customers() if me is None or c["id"] in me["customers"]]
                if (me or not person) else [],
                "tenant": tenant.describe() if tenant else None,
                "tenants": tenant.choices(person.email if person else None, request.state.role == "admin") if tenant else [],
                "promotes_to": (lambda t: t and {k: t[k] for k in ("id", "name", "label")})(next_for(request)),
                "bill": sees_bill(request)}

    async def noted(request: Request) -> None:
        """What a call that changes something will be logged as, once it has worked (audit.py)."""
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return
        route = getattr(request.scope.get("route"), "path", "")
        body = None
        if "json" in request.headers.get("content-type", ""):
            try:
                body = await request.json()
            except ValueError:
                pass
        try:
            change = audit.entry(request.method, route, request.path_params, body)
        except Exception:
            log.exception("couldn't describe %s %s", request.method, route)
            change = {"action": f"{request.method} {request.url.path}"}
        if change:
            change["home"] = route.startswith(("/api/admin/tenants", "/api/admin/customers")) or route == "/api/admin/users/{email}/tenants"
            change["was"] = await run_in_threadpool(audit.before, store, directory, request.method, route, request.path_params)
            request.state.change = change

    auth = [Depends(authorized), Depends(noted)]

    # -- users and customers: admins only (users.allowed_for refuses everyone else) ------

    def users_call(fn: Callable[[], Any]) -> Any:
        try:
            return jsonable_encoder(fn())
        except users_mod.UsersError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.get("/api/admin/users", dependencies=auth)
    def admin_users() -> dict[str, Any]:
        """Every user (role, customers, last sign-in) and every customer (with its members)."""
        loaded = access_mod.table_tags(store).values()
        return users_call(lambda: {"users": directory.users(), "customers": directory.customers(),
                                   # each loaded table's tags, so the page can say how many tables a choice shows
                                   "table_tags": [sorted(t) for t in loaded], "tags": [t for t, _ in store.all_tags()],
                                   "untagged": sorted(s.name for s in store.list_sources() if s.name not in store.tags_by_source()),
                                   "tenant": tenant.describe() if tenant else None,
                                   # which tenants each has been given, for the page to show and change
                                   "members": tenant.server.control.all_members() if tenant else {},
                                   "roles": list(users_mod.ROLES),
                                   "role_names": users_mod.ROLE_NAMES, "role_what": users_mod.ROLE_WHAT})

    @app.put("/api/admin/users/{email}", dependencies=auth)
    def admin_save_user(email: str, body: UserIn, request: Request) -> dict[str, Any]:
        """Add a user, or change one's role and customers (an admin belongs to every customer). A new
        user is emailed a temporary password (they can also sign in with Google or Microsoft). With several
        tenants, it's their role in this one; someone who already signs in to another keeps their password."""
        new = directory.user(email) is None
        known = directory.people.knows(email.strip().lower())
        user = users_call(lambda: directory.save_user(
            email, body.role, body.customers, body.name, body.access.model_dump(by_alias=True) if body.access else None))
        if new and known:
            user = {**user, "invitation": {"emailed": False, "already": True}}
        elif new:
            invitation = give_temporary_password(user["email"], request, body.page_url, reset=False)
            user = {**users_call(lambda: directory.user(user["email"])), "invitation": invitation}
        return user

    @app.post("/api/admin/users/{email}/reset-password", dependencies=auth)
    def admin_reset_password(email: str, body: PageIn, request: Request) -> dict[str, Any]:
        """Give the user a new temporary password, emailed to them; they choose their own when they sign in."""
        user = directory.user(email)
        if user is None:
            raise HTTPException(404, f"{email} isn't a user")
        return {"email": user["email"], **give_temporary_password(user["email"], request, body.page_url, reset=True)}

    @app.put("/api/admin/users/{email}/disabled", dependencies=auth)
    def admin_disable_user(email: str, body: DisableIn, request: Request) -> dict[str, Any]:
        """Disable someone for now (they can't sign in, and their sessions stop working), or enable them again."""
        return users_call(lambda: directory.set_disabled(email, body.disabled, by=user_of(request)))

    @app.delete("/api/admin/users/{email}", dependencies=auth)
    def admin_remove_user(email: str) -> dict[str, Any]:
        out = users_call(lambda: {"removed": directory.remove_user(email)})
        store.forget_person(email)
        return out

    # -- tenants (tenants.py): super admins only, like everything under /api/admin ------------------

    def tenants_call(fn: Callable[[], Any]) -> Any:
        if tenant is None:
            raise HTTPException(409, "this eyetable serves one organization; on the server, eyetable tenants setup makes it serve several")
        return users_call(fn)

    @app.get("/api/admin/tenants", dependencies=auth)
    def admin_tenants() -> dict[str, Any]:
        return tenants_call(lambda: {"tenants": tenant.server.list(), "customers": tenant.server.customers(), "can_create": tenant.server.can_create})

    @app.post("/api/admin/tenants", dependencies=auth)
    def admin_add_tenant(body: TenantIn) -> dict[str, Any]:
        """Add a tenant to a customer, and make its eyetable: a database, logins and encryption key of its own."""
        return tenants_call(lambda: tenant.server.add(body.name, body.customer))

    @app.post("/api/admin/tenants/{tenant_id}/create", dependencies=auth)
    def admin_create_tenant(tenant_id: int) -> dict[str, Any]:
        """Make the eyetable of a tenant that has none yet."""
        return tenants_call(lambda: tenant.server.create(tenant_id))

    @app.put("/api/admin/tenants/{tenant_id}", dependencies=auth)
    def admin_change_tenant(tenant_id: int, body: TenantChangeIn) -> dict[str, Any]:
        """Rename a tenant, pause it (nobody signs in, nothing loads, its data stays) or resume it, say which
        private addresses its sources may reach, or which customer it is."""
        return tenants_call(lambda: tenant.server.change(tenant_id, body.name, body.paused, body.allow, body.customer, body.folders))

    @app.delete("/api/admin/tenants/{tenant_id}", dependencies=auth)
    def admin_remove_tenant(tenant_id: int) -> dict[str, Any]:
        """Take a tenant that has no eyetable and no people off the list. Never deletes data."""
        return tenants_call(lambda: {"removed": tenant.server.control.remove_tenant(tenant_id)})

    @app.put("/api/admin/customers/{customer_id}/path", dependencies=auth)
    def admin_set_path(customer_id: int, body: PathIn) -> dict[str, Any]:
        """Link a customer's tenants into a promotion path, first to last (dev, test, prod); none takes it away."""
        return tenants_call(lambda: {"path": [t["id"] for t in tenant.server.control.set_path(customer_id, body.tenants)]})

    @app.put("/api/admin/customers/{customer_id}/billing", dependencies=auth)
    def admin_change_billing(customer_id: int, body: BillingIn) -> dict[str, Any]:
        """Change what a customer is billed (billing.py): the monthly base, how many sources it includes, the price of
        each one more, and the days of notice to cancel. What's left out stays as it is."""
        values = {"base_cents": body.base, "included": body.included, "extra_cents": body.extra, "notice_days": body.notice_days}
        return tenants_call(lambda: tenant.server.change_billing(
            customer_id, **{k: int(v * 100) if k.endswith("cents") else v for k, v in values.items() if v is not None}))

    # -- promoting to the next tenant (promote.py): from this one, along the path, for who may change both ----

    def path_for(request: Request) -> list[dict[str, Any]]:
        if tenant is None:
            return []
        who = user_of(request) or ""
        return tenant.path(who if "@" in who else None, request.state.role)

    def next_for(request: Request) -> dict[str, Any] | None:
        who = user_of(request) or ""
        return tenant.next(who if "@" in who else None, request.state.role) if tenant else None

    def promoting(request: Request, fn: Callable[[Any], Any]) -> Any:
        power_only(request, "promoting to another tenant")
        to = next_for(request)
        if to is None:
            raise HTTPException(409, "there's no next tenant you can promote to from here: a super admin links a customer's tenants, and "
                                     "you need to be a power user in both")
        try:
            return jsonable_encoder(fn(to))
        except promote.PromoteError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        except users_mod.UsersError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    def this_side() -> Any:
        return tenant.side(tenant.server.control.tenant(tenant.id))

    @app.get("/api/promotion", dependencies=auth)
    def compare_with_next(request: Request) -> dict[str, Any]:
        """Everything here against the next tenant on the path: what promoting each thing would change there, and
        what wouldn't be seamless about it. Changes nothing."""
        def go(to: dict[str, Any]) -> dict[str, Any]:
            b = tenant.side(to)
            return {"from": tenant.describe(), "to": {k: to[k] for k in ("id", "name", "label")}, "path": [{k: t[k] for k in ("id", "name", "label")} for t in path_for(request)],
                    **promote.plan(this_side(), b), "past": b.store.list_promotions(tenant.id)}
        return promoting(request, go)

    @app.post("/api/promotion", dependencies=auth)
    def promote_to_next(body: PromoteIn, request: Request) -> dict[str, Any]:
        """Put the picked items into the next tenant. Its data, connections, passwords and people stay its own."""
        return promoting(request, lambda to: promote.promote(this_side(), tenant.side(to), body.items, body.seen, user_of(request) or "API token",
                                                             schedules=body.schedules, load=body.load))

    @app.get("/api/promotion/places", dependencies=auth)
    def promotion_places(request: Request) -> dict[str, Any]:
        """Where each source reads at every stage of the path, without passwords."""
        def go(_: Any) -> dict[str, Any]:
            path = [t for t in path_for(request) if t["status"] == "active"]
            sides = [tenant.side(t) for t in path]
            return {"path": [{"id": s.id, "name": s.name, "label": s.label, "jumps": [j.name for j in s.store.list_jump_hosts()]} for s in sides],
                    "sources": promote.places(sides)}
        return promoting(request, go)

    @app.put("/api/promotion/places/{name}", dependencies=auth)
    def set_promotion_place(name: str, body: PlaceIn, request: Request) -> dict[str, Any]:
        """Say where a source reads in a later stage: before it's promoted there, or after."""
        def go(_: Any) -> dict[str, Any]:
            path = path_for(request)
            later = path[[t["id"] for t in path].index(tenant.id) + 1:]
            to = next((t for t in later if t["id"] == body.tenant_id), None)
            if to is None:
                raise HTTPException(404, "that isn't a later stage of this path that you can change")
            return promote.set_place(name, body.model_dump(by_alias=True, exclude={"tenant_id"}), this_side(), tenant.side(to), user_of(request) or "API token")
        return promoting(request, go)

    # -- a customer's own bill, for its power users ----------------------------------------------------

    def billed_systems() -> dict[str, str]:
        """{key: name} of the systems the sources here come from: what a bill counts."""
        out = {}
        for src in store.list_sources():
            if src.type == "file":
                key, name = "files", "Uploaded files"
            elif src.type == "gsheet":
                key, name = ("excel", "Excel online") if src.config.get("provider") == "microsoft" else ("sheets", "Google Sheets")
            else:
                at = connection_of(src) or {"key": f"source:{src.name}", "label": src.name}
                key, name = at["key"], at["label"]
            out[key] = name
        return out

    app.state.billed_systems = billed_systems

    def sees_bill(request: Request) -> bool:
        """A customer's bill covers all its tenants, so it's for super admins and those who are power users in every one."""
        if tenant is None or tenant.customer["home"]:
            return False
        who = user_of(request) or ""
        return request.state.role == "admin" or tenant.runs_the_account(who if "@" in who else None, request.state.role)

    def billed(request: Request) -> None:
        power_only(request, "the bill")
        if tenant is None or tenant.customer["home"]:
            raise HTTPException(409, "this eyetable isn't billed")
        if not sees_bill(request):
            raise HTTPException(403, "the bill covers all of your organization's tenants, so it's for people who are power users in every one of them")

    def own_power_user(request: Request, what: str) -> str:
        """The customer decides this for themselves: not a super admin for them, nor a script."""
        billed(request)
        who = user_of(request) or ""
        if "@" not in who or request.state.role != "power":
            raise HTTPException(403, f"only one of {tenant.customer['name']}'s own power users, signed in, can {what}")
        return who

    def tell_admins(who: str, last_day: dt.date | None) -> None:
        for email in tenant.server.admins():
            try:
                send_mail(email, billing.cancel_email(tenant.customer["name"], who, last_day))
            except HTTPException as exc:  # the admin page says it too
                log.warning("couldn't tell a super admin about a cancellation: %s", exc.detail)

    @app.get("/api/billing", dependencies=auth)
    def own_bill(request: Request) -> dict[str, Any]:
        """What this customer is billed: its plan, the sources counted now, each month so far, and any cancellation."""
        billed(request)
        customer = tenant.customer
        systems = tenant.server.count(customer["id"])
        return jsonable_encoder({"name": customer["name"], "tenants": len(customer["tenants"]), "systems": sorted(systems.values(), key=str.lower),
                                 "yours": request.state.role == "power" and "@" in (user_of(request) or ""), **tenant.server.billing(customer["id"])})

    @app.post("/api/billing/cancel", dependencies=auth)
    def cancel_account(request: Request, after: BackgroundTasks) -> dict[str, Any]:
        """Cancel the account. It works until the notice period is over, then it's paused with its data kept."""
        who = own_power_user(request, "cancel the account")
        last_day = users_call(lambda: tenant.server.cancel(tenant.customer["id"], who))
        after.add_task(tell_admins, who, dt.date.fromisoformat(last_day))
        return {"last_day": last_day}

    @app.post("/api/billing/keep", dependencies=auth)
    def keep_account(request: Request, after: BackgroundTasks) -> dict[str, Any]:
        """Take the cancellation back, while the notice period runs."""
        who = own_power_user(request, "keep the account")
        users_call(lambda: tenant.server.keep(tenant.customer["id"]))
        after.add_task(tell_admins, who, None)
        return {"kept": True}

    @app.put("/api/admin/users/{email}/tenants", dependencies=auth)
    def admin_assign_user(email: str, body: MembersIn) -> dict[str, Any]:
        """Give someone exactly these tenants, with a role in each. In a new one they see nothing until it's
        chosen (power users see everything)."""
        return tenants_call(lambda: {"tenants": tenant.server.assign(email, {m.tenant_id: users_mod.parse_role(m.role) for m in body.tenants})})

    @app.get("/api/admin/tokens", dependencies=auth)
    def admin_tokens() -> list[dict[str, Any]]:
        """This tenant's API tokens, for scripts and webhooks (the tokens themselves aren't kept)."""
        return tenants_call(lambda: tenant.server.control.list_tokens(tenant.id))

    @app.post("/api/admin/tokens", dependencies=auth)
    def admin_add_token(body: TokenIn, request: Request) -> dict[str, Any]:
        return tenants_call(lambda: {"token": tenant.server.control.add_token(
            tenant.id, body.name, users_mod.parse_role(body.role), user_of(request))})

    @app.delete("/api/admin/tokens/{token_id}", dependencies=auth)
    def admin_remove_token(token_id: int) -> dict[str, Any]:
        return tenants_call(lambda: tenant.server.control.remove_token(tenant.id, token_id) or {"removed": token_id})

    @app.post("/api/admin/customers", dependencies=auth)
    def admin_add_customer(body: CustomerIn) -> dict[str, Any]:
        return users_call(lambda: tenant.server.control.add_customer(body.name) if tenant else directory.save_customer(body.name))

    @app.put("/api/admin/customers/{customer_id}", dependencies=auth)
    def admin_rename_customer(customer_id: int, body: CustomerIn) -> dict[str, Any]:
        return users_call(lambda: tenant.server.control.rename_customer(customer_id, body.name) if tenant
                          else directory.save_customer(body.name, customer_id))

    @app.delete("/api/admin/customers/{customer_id}", dependencies=auth)
    def admin_remove_customer(customer_id: int) -> dict[str, Any]:
        return users_call(lambda: {"removed": (tenant.server.control if tenant else directory).remove_customer(customer_id)})

    def db_source_tables(src, datasets) -> list[dict[str, Any]]:
        """Each table a database source loads, with its rows and when it last loaded."""
        loads = store.table_loads(src.name)
        increments = store.increments()
        hidden = store.hidden()
        keyed, histories = store.keyed_tables(), store.histories()
        samples, warned = store.samples(), store.table_warnings()
        catalog = {d.key: d for d in datasets}
        out = []
        for item in dbconnect.db_tables(src.config):
            table = item.get("target") or table_name(src.name, item["name"])
            finished, written, mode = loads.get(item["key"], (None, None, None))
            # a replace writes the whole table, so its count is the table's; otherwise count it
            rows = written if mode == "replace" else store.count_rows(table)
            out.append({"key": item["key"], "schema": item["schema"], "name": item["table"], "kind": item.get("kind", "table"),
                        "table": table, "rows": rows, "last_loaded_at": finished, "incremental": increments.get(table),
                        "split": (item.get("split") or {}).get("column"), "hidden": table in hidden,
                        "key": table in keyed, "history": table in histories, "sampled": table in samples,
                        "warnings": warned.get(table, []),
                        "source_rows": catalog[item["key"]].row_count if item["key"] in catalog else None,
                        "columns": len(catalog[item["key"]].columns) if item["key"] in catalog else None})
        return out

    def main_table(src) -> str:
        """The table a single-table source's name stands for in queries."""
        if src.type == "dbtable":
            return targets.table_for(src, dbconnect.db_tables(src.config)[0]["name"])
        return targets.table_for(src)

    def source_summary(src, tags: dict[str, list[str]] | None = None) -> dict[str, Any]:
        datasets = [d for _, d in store.list_datasets(src.name)]
        summary: dict[str, Any] = {
            "name": src.name,
            "type": src.type,
            "tags": (tags if tags is not None else store.tags_by_source()).get(src.name, []),
            "created_at": src.created_at,
            "updated_at": src.updated_at,
            "last_loaded_at": store.last_loaded(src.name),
            "datasets": len(datasets),
            "destination": (src.config or {}).get("destination") or "eyetable",  # where its data loads (destinations.py)
            "jump": (src.config or {}).get("jump"),  # the jump box it's reached through, if any (jumpbox.py)
        }
        if src.type == "dbtable":
            tables = db_source_tables(src, datasets)
            counted = [t["rows"] for t in tables if t["rows"] is not None]
            summary.update(
                table=tables[0]["table"],
                incremental=tables[0]["incremental"] if len(tables) == 1 else None,
                rows=sum(counted) if counted else None,
                columns=tables[0]["columns"] if len(tables) == 1 else None,
                last_upload=None,
                tables=tables,
            )
        elif src.type in SINGLE_TABLE_TYPES:
            table = targets.table_for(src)
            uploads = store.list_uploads(src.name, limit=1)
            if src.type == "file" and src.config.get("pattern"):
                summary["file_set"] = {"folder": src.config.get("folder"), "pattern": src.config["pattern"]}
            summary.update(
                table=table,
                hidden=table in store.hidden(),
                key=table in store.keyed_tables(),
                history=store.has_history(table),
                sampled=store.sampled(table),
                warnings=(store.get_shape(table) or {}).get("warnings") or [],
                incremental=store.get_increment(table),
                provider=src.config.get("provider", "google") if src.type == "gsheet" else None,
                rows=store.count_rows(table),
                columns=len(datasets[0].columns) if datasets else None,
                last_upload=uploads[0] if uploads else None,
            )
        if src.type == "curl" and src.config.get("statements"):
            try:
                summary["statement_count"] = statement_count(src.config["statements"])
            except ValueError:  # e.g. a fixed date range that "today" has moved past
                summary["statement_count"] = 0
            window = targets.statement_window(src)
            if window:  # incremental loads run these statements and replace their rows
                try:
                    count = statement_count(window)
                except ValueError:
                    count = 0
                start = next((p["incremental_from"] for p in src.config["statements"]["parts"] if p.get("incremental_from")), None)
                summary["statement_window"] = {"from": start, "statements": count}
        summary["connection"] = connection_of(src)
        return summary

    def connection_of(src) -> dict[str, str] | None:
        """Where a source's data comes from, so the page can group sources that share it."""
        c = src.config
        if src.type == "dbtable" and c.get("label"):
            return {"key": "db:" + c["label"].lower(), "label": c["label"]}
        if src.type == "gsheet" and c.get("spreadsheet_id"):
            return {"key": "sheet:" + c["spreadsheet_id"],
                    "label": c.get("file_title") or ("Excel file" if c.get("provider") == "microsoft" else "Google Sheet")}
        if src.type == "curl":
            try:
                host = urllib.parse.urlsplit(stored_request(c)["url"]).hostname
            except (KeyError, IndexError, TypeError, ValueError):
                return None
            return {"key": "api:" + host, "label": host} if host else None
        return None

    def get_source(name: str):
        try:
            return store.get_source(name)
        except SourceNotFound:
            raise HTTPException(404, f"no source named {name!r}") from None

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "version": __version__}

    @app.get("/api/sources", dependencies=auth)
    def list_sources(request: Request) -> list[dict[str, Any]]:
        tags, scope = store.tags_by_source(), scope_of(request)
        return jsonable_encoder([source_summary(s, tags) for s in store.list_sources() if scope is None or scope.source(s.name)])

    @app.put("/api/sources/{name}/tags", dependencies=auth)
    def set_tags(name: str, body: TagsIn) -> dict[str, Any]:
        """Replace a source's tags. "#Base", "base" and " base " all mean #base."""
        get_source(name)
        try:
            tags = [normalize_tag(t) for t in body.tags]
            if access_mod.ALL in tags:
                raise ValueError("#all means every tag, when choosing what someone sees; pick another name")
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        store.set_source_tags(name, tags)
        return jsonable_encoder(source_summary(store.get_source(name)))

    @app.get("/api/tags", dependencies=auth)
    def list_tags(request: Request) -> list[dict[str, Any]]:
        """Every tag in use, with its sources."""
        scope = scope_of(request)
        by_tag: dict[str, list[str]] = {}
        for source, tags in store.tags_by_source().items():
            for tag in tags:
                by_tag.setdefault(tag, []).append(source)
        last_runs = store.last_tag_runs()
        out = []
        for t, _ in store.all_tags():
            sources, last = sorted(by_tag.get(t, [])), last_runs.get(t)
            if scope is not None:
                sources = [s for s in sources if scope.source(s)]
                if last and not all(scope.source(str(r.get("source"))) for r in last.results):
                    last = None
                if not sources:
                    continue
            out.append({"tag": t, "sources": sources, "running": groups.is_running(f"#{t}"), "last_run": last})
        return jsonable_encoder(out)

    @app.post("/api/tags/{tag}/run", dependencies=auth, status_code=202)
    def run_tag(tag: str, body: ReloadIn | None = None) -> dict[str, Any]:
        """Start reloading every source with the tag; poll /api/group-runs/{run_id} for progress."""
        try:
            tag = normalize_tag(tag)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        try:
            run_id = groups.run_tag(tag, google_token=sign_ins(body),
                                    incremental=bool(body and body.incremental))
        except LookupError as exc:
            raise HTTPException(404, str(exc).strip("'\"")) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"run_id": run_id}

    @app.get("/api/sources/{name}", dependencies=auth)
    def source_detail(name: str) -> dict[str, Any]:
        src = get_source(name)
        return jsonable_encoder({
            **source_summary(src),
            "catalog": [d.to_dict() for _, d in store.list_datasets(name)],
            "uploads": store.list_uploads(name, limit=25),
            "runs": store.list_runs(name, limit=25),
            **({"request": components(src.config), "statements": src.config.get("statements")} if src.type == "curl" else {}),
        })

    def holds_secret(config: Any) -> bool:
        """Whether a source's config has a saved password, key or certificate, or names one (${NAME})."""
        if isinstance(config, dict):
            return any(holds_secret(v) for v in config.values())
        if isinstance(config, list):
            return any(holds_secret(v) for v in config)
        return isinstance(config, str) and (config.startswith((ENC_PREFIX, saved.PREFIX)) or bool(env_refs(config)))

    def command_secret(command: str | None) -> bool:
        """Whether a curl command carries a password or key, or names one (${NAME})."""
        if not command or not command.strip():
            return False
        try:
            return bool(env_refs(command) or build_collection(parse_curl(command))[1])
        except ValueError:
            return False  # not a usable command: the request itself says why

    def settings_of(src) -> dict[str, Any]:
        """A source's connection settings for the page, secrets left out."""
        c = src.config
        out: dict[str, Any] = {"type": src.type}
        if src.type == "dbtable":
            out.update(format="odbc" if "odbc" in c else "dynamics" if "dynamics" in c else "url",
                       connection=describe_dynamics(c) if "dynamics" in c else c.get("odbc") or c.get("url"),
                       has_password=bool(c.get("password")), schema=c.get("schema"), table=c.get("table"),
                       kind=c.get("kind"), label=c.get("label"), tables=len(dbconnect.db_tables(c)))
            if c.get("entra"):
                sign_in = c["entra"]
                out["entra"] = {**sign_in, "signed_in": entra_tokens.signed_in(sign_in["username"], sign_in["authority"])}
        elif src.type == "curl":
            cert = c.get("client_cert")
            identity = None
            if cert:
                try:
                    identity = describe_certificate(decrypt_secrets(cert["pem"], engine.secret_key))
                except ValueError:
                    identity = {}
                identity.update(host=cert.get("host"), port=cert.get("port"), has_ca=bool(cert.get("ca")))
            secrets = secret_places(c)
            for secret in secrets:  # say when a "Bearer " goes in front, so just the token can be pasted
                now = saved.read(c["variables"][secret["name"]])
                try:
                    scheme = now[1] if now else auth_scheme(decrypt_secrets(c["variables"][secret["name"]], engine.secret_key))
                except ValueError:
                    scheme = None
                secret["scheme"] = scheme.strip() if scheme else None
            out.update(secrets=secrets, certificate=identity, request=components(c))
        elif src.type == "gsheet":
            out.update(url=c.get("url"), tab=c.get("tab_title"), file=c.get("file_title"),
                       provider=c.get("provider", "google"))
        elif src.type == "file":
            uploads = store.list_uploads(src.name, limit=1)
            out.update(folder=c.get("folder"), pattern=c.get("pattern"),
                       filename=uploads[0].filename if uploads else None)
            if c.get("pattern"):
                try:
                    files = filesets.matching_files(c.get("folder", ""), c["pattern"], engine.server_files)
                    out.update(files=filesets.describe_files(files), file_count=len(files), files_error=None)
                except filesets.FileSetProblem as exc:
                    out.update(files=[], file_count=0, files_error=str(exc))
        out["name"] = src.name
        out["uses"] = saved.used_in(c)
        return out

    @app.get("/api/sources/{name}/settings", dependencies=auth)
    def source_settings(name: str, request: Request) -> dict[str, Any]:
        """How a source connects, with passwords, tokens and keys left out."""
        names = [s["name"] for s in store.list_saved()] if users_mod.is_power(request.state.role) else []
        return jsonable_encoder({**settings_of(get_source(name)), "saved": names})

    # -- saved secrets (saved.py): in, never out --------------------------------------------

    saved_secrets = saved.SavedSecrets(store, lambda: engine.secret_key)

    def saved_call(fn: Callable[[], Any]) -> Any:
        try:
            return jsonable_encoder(fn())
        except saved.SavedSecretError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.get("/api/saved-secrets", dependencies=auth)
    def list_saved_secrets(request: Request) -> dict[str, Any]:
        """Each saved secret by name: what uses it, when it was last changed and used, and when it expires. Also which
        sources keep one of their own. Never a value."""
        power_only(request, "saved secrets")
        return saved_call(saved_secrets.list)

    @app.post("/api/saved-secrets", dependencies=auth)
    def add_saved_secret(body: SavedSecretIn, request: Request) -> dict[str, Any]:
        return saved_call(lambda: saved_secrets.add(body.name, body.value, body.note, body.expires_on, user_of(request),
                                                    body.origin.model_dump() if body.origin else None))

    @app.put("/api/saved-secrets/{name}", dependencies=auth)
    def change_saved_secret(name: str, body: SavedSecretChangeIn, request: Request) -> dict[str, Any]:
        return saved_call(lambda: saved_secrets.change(name, body.value, body.note, body.expires_on, user_of(request)))

    @app.delete("/api/saved-secrets/{name}", dependencies=auth)
    def remove_saved_secret(name: str) -> dict[str, Any]:
        return saved_call(lambda: saved_secrets.remove(name))

    @app.put("/api/sources/{name}/settings", dependencies=auth)
    def change_settings(name: str, body: SettingsIn, request: Request) -> dict[str, Any]:
        """Change how a source connects. With test (the default), nothing is saved unless it works."""
        src = get_source(name)
        if src.type != "file" and (src.type != "curl" or holds_secret(src.config) or body.secrets or body.use or body.certificate
                                   or command_secret(body.command)):
            power_only(request, "changing a connection that has a password, key or sign-in")
        if env_refs([body.folder, body.pattern]):
            power_only(request, "using a saved setting (${NAME})")
        try:
            if src.type == "dbtable":
                warnings = engine.update_db_source(name, body.connection, body.password, body.schema_, body.table, body.test, body.use)
            elif src.type == "curl":
                certificate = body.certificate.read() if body.certificate else None
                warnings = engine.update_curl_source(name, body.command, body.secrets, certificate,
                                                     body.remove_certificate, body.test, body.use)
            elif src.type == "file":
                name, warnings = engine.update_file_source(name, body.folder, body.pattern, body.name, body.test)
            else:
                raise HTTPException(400, f"a {src.type} source's settings can't be changed here")
        except ValueError as exc:
            raise problem(exc) from None
        return jsonable_encoder({**settings_of(store.get_source(name)), "warnings": warnings, "tested": body.test, "saved": [s["name"] for s in store.list_saved()] if users_mod.is_power(request.state.role) else []})

    def db_source(name: str):
        src = get_source(name)
        if src.type != "dbtable":
            raise HTTPException(400, f"{name} isn't a database source")
        return src

    @app.get("/api/sources/{name}/objects", dependencies=auth)
    def source_objects(name: str) -> dict[str, Any]:
        """Every table and view in a database source's database, and which the source loads."""
        src = db_source(name)
        try:
            with engine._open("dbtable", src.config) as conn:
                objects = conn.objects()
        except ValueError as exc:
            raise problem(exc) from None
        chosen = {(i["schema"], i["table"]) for i in dbconnect.db_tables(src.config)}
        for obj in objects:
            obj["chosen"] = (obj["schema"], obj["name"]) in chosen
        return jsonable_encoder({"label": src.config.get("label"), "objects": objects})

    @app.put("/api/sources/{name}/tables", dependencies=auth, status_code=202)
    def choose_source_tables(name: str, body: TablesIn, request: Request) -> dict[str, Any]:
        """Load exactly these tables and views from the source's database, in the background."""
        src = db_source(name)
        if env_refs(body.model_dump()):
            power_only(request, "using a saved setting (${NAME})")
        kept = {(t.schema_, t.name) for t in body.tables}
        if any((i["schema"], i["table"]) not in kept for i in dbconnect.db_tables(src.config)):
            power_only(request, "taking a table out of a source, which deletes its loaded copy,")
        chosen = [{"schema": t.schema_, "name": t.name, "kind": t.kind} for t in body.tables]
        if not chosen:
            raise HTTPException(400, "choose at least one table or view")

        def work() -> dict[str, Any]:
            done = engine.set_db_tables(name, chosen)
            failed = [r for r in done["results"] if r.status != "succeeded"]
            return {"added": done["added"], "removed": done["removed"],
                    "failed": [{"key": r.dataset_key, "error": r.error} for r in failed],
                    "rows": sum(r.rows for r in done["results"]),
                    "source": source_summary(store.get_source(name))}

        return {"job_id": start_job("tables", work)}

    def curl_source(name: str):
        src = get_source(name)
        if src.type != "curl":
            raise HTTPException(400, f"{name} isn't a curl source")
        return src

    def checked_statements(src, body: StatementsIn) -> dict[str, Any]:
        try:
            return clean_statements(src.config, body.model_dump())
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.post("/api/sources/{name}/statements/preview", dependencies=auth)
    def preview_set(name: str, body: StatementsIn) -> dict[str, Any]:
        """What a set would send. Sends nothing and saves nothing."""
        src = curl_source(name)
        return preview_statements(src.config, checked_statements(src, body))

    @app.put("/api/sources/{name}/statements", dependencies=auth)
    def save_set(name: str, body: StatementsIn, request: Request) -> dict[str, Any]:
        """Make the source run as this set from now on."""
        src = curl_source(name)
        if env_refs(body.model_dump()):  # a set could otherwise put a saved setting into the request
            power_only(request, "using a saved setting (${NAME}) in a request")
        plan = checked_statements(src, body)
        store.save_source(name, src.type, {**src.config, "statements": plan})
        return preview_statements(src.config, plan)

    @app.delete("/api/sources/{name}/statements", dependencies=auth)
    def remove_set(name: str) -> dict[str, Any]:
        """Back to the single statement."""
        src = curl_source(name)
        store.save_source(name, src.type, {k: v for k, v in src.config.items() if k != "statements"})
        return jsonable_encoder(source_summary(store.get_source(name)))

    @app.get("/api/sources/{name}/preview", dependencies=auth)
    def preview(name: str, limit: int = 20, table: str | None = None) -> dict[str, Any]:
        src = get_source(name)
        if src.type not in SINGLE_TABLE_TYPES:
            raise HTTPException(400, "preview is available for file and Google Sheet sources")
        if src.type == "dbtable" and table:
            if table not in targets.tables(src):
                raise HTTPException(404, f"{name} has no table {table}")
        else:
            table = main_table(src)
        if not store.table_exists(table):
            return {"table": table, "columns": [], "rows": []}
        rows = store.read_table(table, limit=max(1, min(limit, 500)))
        columns = list(rows[0]) if rows else []
        return jsonable_encoder({
            "table": table,
            "columns": columns,
            "rows": [[_json_safe(r[c]) for c in columns] for r in rows],
        })

    def file_aliases(scope: access_mod.Scope | None = None) -> dict[str, str]:
        return {s.name: main_table(s) for s in store.list_sources()
                if s.type in SINGLE_TABLE_TYPES and (scope is None or scope.source(s.name))}

    OTHER_DATABASE = "queries on another destination's database aren't available to someone who sees only some of the data"

    @app.get("/api/schema", dependencies=auth)
    def schema(request: Request, destination: str | None = None) -> dict[str, Any]:
        """What the query window can query: each source by name, and every table (of eyetable's own
        database, or of another destination)."""
        scope = scope_of(request)
        if destination and destination != "eyetable":
            if scope is not None:
                raise HTTPException(403, OTHER_DATABASE)
            from eyetable import destquery

            try:
                return jsonable_encoder(destquery.schema(store, destination))
            except QueryError as exc:
                raise HTTPException(400, str(exc)) from None
        sources = []
        for src in store.list_sources():
            if scope is not None and not scope.source(src.name):
                continue
            entry: dict[str, Any] = {"name": src.name, "type": src.type}
            if src.type in SINGLE_TABLE_TYPES:
                entry["table"] = main_table(src)
            if src.type == "dbtable":
                entry["tables"] = targets.tables(src)
            sources.append(entry)
        tables = queries.tables()
        if scope is not None:
            readable = queries.readable(scope.tables())
            tables = [t for t in tables if t["table"] in readable]
        from eyetable import functions

        try:  # the functions too (as_of and the like); a problem reading them never hides the tables
            funcs = functions.listed(store.db, [store.data_schema, queries.views_schema],
                                     path=[store.data_schema, queries.views_schema], sample_table=functions.history_table(tables))
        except Exception:
            funcs = []
        return {"destination": "eyetable", "dialect": store.db.dialect.name, "sources": sources, "tables": tables,
                "functions": jsonable_encoder(funcs)}

    @app.post("/api/query", dependencies=auth)
    def query(body: QueryIn, request: Request) -> dict[str, Any]:
        """Run one read-only query; file sources are queryable by their own names."""
        scope = scope_of(request)
        try:
            if body.destination and body.destination != "eyetable":  # another destination's database
                if scope is not None:  # it's read with the rights eyetable loads with, which see everything there
                    raise HTTPException(403, OTHER_DATABASE)
                from eyetable import destquery

                result = destquery.run(store, body.destination, body.sql, body.limit, queries.timeout_ms / 1000)
            else:
                result = queries.run(body.sql, body.limit, file_aliases(scope), scope.tables() if scope else None)
        except QueryError as exc:
            raise HTTPException(400, str(exc)) from None
        return jsonable_encoder({
            "columns": result.columns,
            "rows": [[_json_safe(v) for v in row] for row in result.rows],
            "row_count": len(result.rows),
            "truncated": result.truncated,
            "limit": body.limit,
            "elapsed_ms": result.elapsed_ms,
        })

    # -- destinations: the databases sources load into (see destinations.py) --------

    from eyetable.destinations import Destinations, DestinationError

    dests = Destinations(store, engine.secret_key)
    # What this eyetable's connections go through (network.py). They're its own: a server holds one for each tenant.
    jumps = jumpbox.JumpHosts(store, engine.secret_key, store.network.guard)
    entra_tokens = entra.EntraTokens(store, engine.secret_key, os.environ.get("EYETABLE_ENTRA_CLIENT_ID"))
    store.network.jumps, store.network.entra = jumps, entra_tokens

    def dest_call(fn: Callable[[], Any]) -> Any:
        try:
            return jsonable_encoder(fn())
        except DestinationError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.get("/api/destinations", dependencies=auth)
    def list_destinations(request: Request) -> list[dict[str, Any]]:
        """Every destination (eyetable's own first), with the sources routed to each."""
        found, scope = dest_call(dests.list), scope_of(request)
        if scope is not None:  # just where the sources they see go
            used = {(s.config or {}).get("destination") or "eyetable": True for s in store.list_sources() if scope.source(s.name)}
            keep = ("id", "name", "kind", "builtin", "sources")
            found = [{k: v for k, v in d.items() if k in keep} for d in found if d["id"] == "eyetable" or d["id"] in used]
            for d in found:
                d["sources"] = [s for s in d.get("sources") or [] if scope.source(s)]
        return found

    @app.post("/api/destinations/test", dependencies=auth)
    def test_destination(body: DestinationTestIn) -> dict[str, Any]:
        """Connect to a destination (saved, or a connection string not saved yet) and report what's there."""
        return dest_call(lambda: dests.test(body.id, body.connection, body.schema_))

    @app.post("/api/destinations", dependencies=auth)
    def add_destination(body: DestinationIn) -> dict[str, Any]:
        if not body.connection.strip():
            raise HTTPException(400, "paste the destination's connection string")
        return dest_call(lambda: dests.add(body.name, body.connection, body.schema_))

    @app.put("/api/destinations/{dest_id}", dependencies=auth)
    def update_destination(dest_id: str, body: DestinationIn) -> dict[str, Any]:
        return dest_call(lambda: dests.update(dest_id, body.name, body.connection, body.schema_))

    # -- models: joined tables for visualizations, aggregated without fan-out (see modeling.py) ----

    def model_db(destination: str) -> tuple[str, Callable[[str], str], Any]:
        """(its dialect, a ref -> real table, the store of its tables) for a model's database."""
        from eyetable import destquery

        if destination == "eyetable":
            names, db_store = file_aliases(), store
            dialect = store.db.dialect.name
        else:
            try:
                db_store = destquery._store(store, destination)
                names = destquery.aliases(store, destination)
            except QueryError as exc:
                raise HTTPException(404, str(exc)) from None
            dialect = db_store.db.dialect.name
        lowered = {k.lower(): v for k, v in names.items()}
        return dialect, (lambda ref: lowered.get(ref.lower(), ref)), db_store

    def compile_model(row_or_sql: Any, destination: str) -> dict[str, Any]:
        import sqlalchemy as sa

        dialect, real, db_store = model_db(destination)

        def columns_of(ref: str) -> list[dict[str, Any]]:
            try:
                return [{"name": c["name"], "type": str(c["type"])} for c in db_store.columns(real(ref))]
            except sa.exc.NoSuchTableError:
                return []

        def key_of(ref: str, cols: list[str]) -> tuple[list[str], str]:
            table = real(ref)
            saved = store.get_table_key(table)
            try:
                schema, name = db_store.split(table)
                primary = sa.inspect(db_store.db).get_pk_constraint(name, schema=schema).get("constrained_columns")
            except Exception:
                primary = None
            return modeling.row_identity(cols, saved["key"] if saved else None, primary)

        return {**modeling.compile_model(row_or_sql, dialect, columns_of, key_of), "dialect": dialect}

    def run_model_sql(sql: str, destination: str, limit: int, scope: access_mod.Scope | None = None):
        from eyetable import destquery

        if destination == "eyetable":
            return queries.run(sql, limit, file_aliases(scope), scope.tables() if scope else None)
        return destquery.run(store, destination, sql, limit, queries.timeout_ms / 1000)

    def model_sources(row: Any) -> set[str] | None:
        """The sources that load a model's tables; None if one is a view or something else no source loads."""
        try:
            dialect, real, db_store = model_db(row.destination)
            refs = {real(r) for r in modeling.table_refs(row.sql, dialect)}
        except (HTTPException, modeling.ModelError):
            return None
        out: set[str] = set()
        refs_left = set(refs)
        for src in store.list_sources():
            if ((src.config or {}).get("destination") or "eyetable") == row.destination:
                for table in access_mod._tables(store, src):
                    found = refs & {table, db_store.current_view(table)}
                    if found:
                        out.add(src.name)
                        refs_left.difference_update(found)
        return out if not refs_left else None

    def model_run(sql: str, destination: str, limit: int, seconds: float) -> Any:
        from eyetable import destquery

        if destination == "eyetable":
            return queries.run(sql, limit, file_aliases(), most=cubes.MOST_ROWS, timeout_s=seconds)
        return destquery.run(store, destination, sql, limit, seconds, most=cubes.MOST_ROWS)

    fast = cubes.FastModels(store, lambda row: compile_model(row.sql, row.destination), model_run, model_sources,
                            lambda: any(i["status"] in ("queued", "running") for i in load_queue.list()))
    app.state.fast_models = fast

    def ask_model(request: Request, row: Any, dimensions: list[str], measures: list[dict[str, Any]],
                  filters: list[dict[str, Any]] | None = None, order: list[dict[str, str]] | None = None, limit: int = 1000,
                  page: int | None = None) -> dict[str, Any]:
        """What anyone asks of a model, whichever way they ask it: only the rows they may see, each table's row
        counted once, from the kept totals when those can answer (cubes.py)."""
        limits = limits_of(request, row)

        def kept(cube: dict[str, Any], dialect: str) -> Any:
            tree = cubes.answer(cube, dialect, dimensions, measures, filters, order, limits,
                                lambda name: store.qualified(store.ref(store.meta_schema, name)))
            return modeling.page_of(tree, page, limit) if tree is not None and page else tree

        found = fast.ask(row, kept, limit)
        sql = None
        if found is None:
            model = compile_model(row.sql, row.destination)
            if page:
                tree = sqlglot.parse_one(modeling.query_sql(model, model["dialect"], dimensions, measures, filters, order, limits),
                                         read=modeling.SQLGLOT_DIALECT.get(model["dialect"], model["dialect"]))
                sql = modeling.page_of(tree, page, limit).sql(dialect=modeling.SQLGLOT_DIALECT.get(model["dialect"], model["dialect"]))
            else:
                sql = modeling.query_sql(model, model["dialect"], dimensions, measures, filters, order, limits)
            # someone given rows of a model needn't see its tables; the model's own SQL and their limits hold them to those rows
            scope = scope_of(request) if sees_all_tables(request, row) else None
            found = fast.remembered(row, sql, limit, lambda: run_model_sql(sql, row.destination, limit, scope))
        return {"result": found[0], "as_of": found[1], "sql": sql if sees_all_tables(request, row) else None}

    def model_call(fn: Callable[[], Any]) -> Any:
        try:
            return jsonable_encoder(fn())
        except modeling.ModelError as exc:
            raise HTTPException(exc.status, str(exc)) from None
        except QueryError as exc:
            raise HTTPException(400, str(exc)) from None

    prefix = tenant.prefix if tenant else ""  # before a published model's address, which has no sign-in to say whose it is

    def model_api(row, role: str | None) -> dict[str, Any]:
        """The model's API: on or off, its path, and (for power users) its key."""
        out: dict[str, Any] = {"enabled": bool(row.api_enabled), "path": f"{prefix}/api/models/{row.name}/rows",
                               "page_size": modeling.PAGE_SIZE, "query": row.api_query}
        if row.api_enabled and row.api_key and users_mod.is_power(role):
            out["key"] = decrypt_secrets({"k": row.api_key}, engine.secret_key)["k"]
        return out

    def fast_view(row: Any) -> dict[str, Any]:
        """Whether a model's totals are kept, since when, and by which columns."""
        k = store.get_model_fast(row.name)
        if k is None:
            return {"enabled": True, "state": "waiting", "keep": [], "built_at": None, "problem": None, "by": [], "left_out": []}
        cube = k.cube if k.sql == row.sql else None
        return {"enabled": k.enabled, "state": "waiting" if k.enabled and k.stale else k.state or "waiting", "problem": k.problem,
                "keep": k.keep or [], "built_at": k.built_at if cube else None, "took_ms": k.took_ms,
                "by": [{"table": (cube.get("labels") or {}).get(p["table"], p["table"]), "columns": list(p["dims"]), "rows": p["rows"]}
                       for p in (cube or {}).get("parts", [])], "left_out": (cube or {}).get("left_out", [])}

    def model_view(row, role: str | None = None) -> dict[str, Any]:
        out = {"name": row.name, "destination": row.destination, "sql": row.sql, "created_by": row.created_by,
               "created_at": row.created_at, "updated_at": row.updated_at, "api": model_api(row, role), "limit_by": row.limit_by or [], "fast": fast_view(row)}
        try:
            out.update(compile_model(row.sql, row.destination), problem=None)
        except (modeling.ModelError, HTTPException) as exc:  # e.g. a table it joins was dropped
            out.update(tables=[], fields=[], problem=getattr(exc, "detail", None) or str(exc))
        return out

    def get_model_row(name: str):
        row = store.get_model(name.strip().lower())
        if row is None:
            raise HTTPException(404, f"there's no model named {name}")
        return row

    @app.get("/api/models", dependencies=auth)
    def list_models(request: Request) -> list[dict[str, Any]]:
        """Every model: its name, the database it's on, and its SQL."""
        out = []
        for r in store.list_models():
            whole = sees_all_tables(request, r)
            if whole or limits_of(request, r):
                out.append({"name": r.name, "destination": r.destination, "sql": r.sql if whole else None, "created_by": r.created_by,
                            "updated_at": r.updated_at, "limit_by": r.limit_by or []})
        return jsonable_encoder(out)

    @app.get("/api/models/{name}", dependencies=auth)
    def get_model(name: str, request: Request) -> dict[str, Any]:
        """A model's tables (each with its row identity) and its fields, named <table>_<column>."""
        row = get_model_row(name)
        return shown_model(request, row, model_view(row, getattr(request.state, "role", None)))

    def shown_model(request: Request, row: Any, out: dict[str, Any]) -> dict[str, Any]:
        """A model as someone may see it: for someone given some of its rows, its columns, not what it's made of."""
        limits = limits_of(request, row)
        out["sees"] = "every row" if limits is None else audit.rows_said(limits)
        if not sees_all_tables(request, row):
            out.update(sql=None, flat_sql=None, tables=[{**t, "ref": t["label"]} for t in out["tables"]],
                       fast={**out["fast"], "problem": None})
        return out

    @app.post("/api/models/{name}/fast", dependencies=auth)
    def model_fast(name: str, body: ModelFastIn) -> dict[str, Any]:
        """Refresh a model's kept totals now (it's done in the background, in a moment), turn them on or off, or
        say which columns to keep them by besides those eyetable picks."""
        row = get_model_row(name)
        values: dict[str, Any] = {"stale": True}
        if body.enabled is not None:
            values["enabled"] = body.enabled
        if body.keep is not None:
            known = {f["name"].lower(): f["name"] for f in model_call(lambda: compile_model(row.sql, row.destination))["fields"]}
            wrong = [k for k in body.keep if k.lower() not in known]
            if wrong:
                raise HTTPException(400, f"the model has no column {', '.join(wrong)}")
            values["keep"] = [known[k.lower()] for k in dict.fromkeys(body.keep)]
        store.save_model_fast(row.name, **values)
        return jsonable_encoder(fast_view(row))

    @app.get("/api/models/{name}/limits", dependencies=auth)
    def model_limits(name: str, request: Request) -> dict[str, Any]:
        """The columns a model's row limits go by, the combinations of their values there are, and the rows each
        person sees. Power users and super admins see every row."""
        power_only(request, "seeing which rows of a model people see")
        row = get_model_row(name)
        rules = store.model_rules(row.name)
        people = [{"email": u["email"], "name": u.get("name"), "role": u["role"], "rules": rules.get(u["email"], []),
                   "sees_tables": tables_seen(u, row)}
                  for u in directory.users() if not users_mod.is_power(u["role"])]
        out: dict[str, Any] = {"fields": row.limit_by or [], "people": people, "values": [], "more": False, "problem": None}
        if row.limit_by:
            try:
                got = ask_model(request, row, row.limit_by, [], limit=MAX_LIMIT)["result"]
                out.update(values=[[_json_safe(v) for v in r] for r in got.rows], more=got.truncated)
            except (modeling.ModelError, QueryError, HTTPException) as exc:
                out["problem"] = str(getattr(exc, "detail", None) or exc)
        return jsonable_encoder(out)

    def tables_seen(user: dict[str, Any], row: Any) -> bool:
        """Whether someone could look past a model's row limits, at its tables themselves."""
        access = directory.access_of(user["email"], user["role"])
        return not access.limited or sees_model(access_mod.Scope(store, access), row.sql, row.destination)

    @app.put("/api/models/{name}/limits", dependencies=auth)
    def set_model_limits(name: str, body: ModelLimitsIn, request: Request) -> dict[str, Any]:
        """Choose the columns a model's row limits go by. Taking one away, or adding one, clears what people were
        given: a rule made for other columns could show too much."""
        row = get_model_row(name)
        known = {f["name"].lower(): f for f in model_call(lambda: compile_model(row.sql, row.destination))["fields"]}
        wrong = [f for f in body.fields if f.lower() not in known]
        if wrong:
            raise HTTPException(400, f"the model has no column {', '.join(wrong)}")
        fields = [known[f.lower()]["name"] for f in dict.fromkeys(body.fields)]
        if [f for f in fields if not cubes.groupable(known[f.lower()])]:
            raise HTTPException(400, "row limits go by columns of text, numbers, dates or yes/no")
        if set(fields) != set(row.limit_by or []):
            for email in store.model_rules(row.name):
                store.save_model_rules(row.name, email, [])
            store.set_model_limits(row.name, fields)
            store.save_model_fast(row.name, stale=True)
        return model_limits(name, request)

    @app.put("/api/models/{name}/limits/{email}", dependencies=auth)
    def set_model_rules(name: str, email: str, body: ModelRulesIn) -> dict[str, Any]:
        """The rows one person sees of a model; no rules: none."""
        row = get_model_row(name)
        if not row.limit_by:
            raise HTTPException(409, "choose the columns the model's row limits go by first")
        if directory.user(email) is None:
            raise HTTPException(404, f"{email} isn't a user")
        rules = []
        for rule in body.rules:
            if set(rule) != set(row.limit_by):
                raise HTTPException(400, f"each rule says what is seen of {' and '.join(row.limit_by)}")
            if all(v is None or v for v in rule.values()):  # a column with no value ticked lets nothing through
                rules.append({f: rule[f] for f in row.limit_by})
        store.save_model_rules(row.name, email, rules)
        return {"email": email.strip().lower(), "rules": rules}

    @app.post("/api/models/{name}/api", dependencies=auth)
    def model_api_switch(name: str, body: ModelApiIn, request: Request) -> dict[str, Any]:
        """Publish what's picked in the model window (grouped by `dimensions`, with `measures`) at
        GET /api/models/<name>/rows?key=..., or stop. Turning it on makes a key if there is none; new_key
        replaces it (the old URL stops working); a new selection replaces the one it returns."""
        row = get_model_row(name)
        key, query = row.api_key, row.api_query
        if body.enabled:
            if body.dimensions or body.measures:
                query = {"dimensions": list(body.dimensions or []),
                         "measures": [{"field": m.field, "agg": m.agg, **({"as": m.as_} if m.as_ else {})} for m in body.measures or []]}
            if not query:
                raise HTTPException(400, "pick what the API returns first: tick columns to group by, or pick aggregates")
            def check() -> None:  # it must make sense for this model
                model = compile_model(row.sql, row.destination)
                modeling.query_sql(model, model["dialect"], query["dimensions"], query["measures"])
            model_call(check)
            if body.new_key or not key:
                key = encrypt_secret(secrets.token_urlsafe(24), engine.secret_key)
        store.set_model_api(row.name, body.enabled, key if body.enabled else None, query)
        return model_api(get_model_row(name), getattr(request.state, "role", None))

    @app.get("/api/models/{name}/rows")
    def model_rows(name: str, request: Request, page: int = 1, key: str | None = None,
                   credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None) -> dict[str, Any]:
        """A published model's result, as picked in the model window (grouped columns and their
        aggregates, each table's row counted once), as JSON: 50 rows a page, with a link to the next
        page. Reached with the model's key (?key=...) or a sign-in or the API token."""
        row = store.get_model(name.strip().lower())
        if key is not None:
            stored = row.api_key if row is not None and row.api_enabled else None
            real = decrypt_secrets({"k": stored}, engine.secret_key)["k"] if stored else ""
            if not real or not secrets.compare_digest(key.encode(), real.encode()):
                auth_failures.hit(client_ip(request))
                raise HTTPException(401, "that key doesn't open this model's API (it may be turned off, or have a new key)")
            if row.limit_by:  # a key says nothing about who is asking
                raise HTTPException(403, "this model shows each person their own rows, so a shared key doesn't open it")
        else:
            authorized(request, credentials)
            if row is None:
                raise HTTPException(404, f"there's no model named {name}")
        if page < 1 or page > 1_000_000:
            raise HTTPException(400, "page is a number from 1")

        query = row.api_query
        if not query:
            raise HTTPException(409, "this model's API has nothing picked to return; publish it again from the model window")

        here = request.url.replace(path=prefix + request.url.path)

        def go() -> dict[str, Any]:
            asked = ask_model(request, row, query["dimensions"], query["measures"], limit=modeling.PAGE_SIZE, page=page)
            result = asked["result"]
            rows = [dict(zip(result.columns, [_json_safe(v) for v in r])) for r in result.rows[:modeling.PAGE_SIZE]]
            first = (page - 1) * modeling.PAGE_SIZE
            more = result.truncated or len(result.rows) > modeling.PAGE_SIZE
            return {
                "model": row.name, "grouped_by": query["dimensions"], "aggregates": query["measures"],
                "page": page, "page_size": modeling.PAGE_SIZE, "columns": result.columns, "as_of": asked["as_of"],
                "row_count": len(rows), "from_row": first + 1 if rows else None, "to_row": first + len(rows) if rows else None,
                "next": str(here.include_query_params(page=page + 1)) if more else None,
                "previous": str(here.include_query_params(page=page - 1)) if page > 1 else None,
                "rows": rows,
            }
        return model_call(go)

    @app.post("/api/models", dependencies=auth)
    def save_model(body: ModelIn, request: Request) -> dict[str, Any]:
        """Save the query window's joins as a model; it must run (one row is fetched to check)."""
        name = body.name.strip().lower()
        if not modeling.NAME.match(name):
            raise HTTPException(400, "a model's name is lowercase letters, digits and _, starting with a letter (at most 63)")
        existing = store.get_model(name)
        if existing and not body.replace:
            raise HTTPException(409, f"there's already a model named {name}; save again to replace it")
        if existing and existing.limit_by:  # its SQL decides what its row limits mean
            power_only(request, "changing a model that has row limits")
        destination = (body.destination or "eyetable").strip() or "eyetable"
        scope = scope_of(request)
        if scope is not None:
            if destination != "eyetable":
                raise HTTPException(403, OTHER_DATABASE)
            if existing and not sees_model(scope, existing.sql, existing.destination):
                raise HTTPException(409, f"the name {name} is taken; pick another")
            if not sees_model(scope, body.sql, destination):
                raise HTTPException(404, "the model names a table that isn't there, or that you don't see")

        def go() -> dict[str, Any]:
            model = compile_model(body.sql, destination)
            run_model_sql(modeling.rows_sql(model, model["dialect"]), destination, 1, scope)
            store.save_model(name, destination, body.sql.strip().rstrip(";").strip(), user_of(request))
            return model_view(store.get_model(name))
        return model_call(go)

    @app.delete("/api/models/{name}", dependencies=auth)
    def remove_model(name: str, request: Request) -> dict[str, Any]:
        row = get_model_row(name)
        if row.limit_by:
            power_only(request, "removing a model that has row limits")
        store.delete_model(row.name)
        return {"removed": row.name}

    @app.post("/api/models/{name}/query", dependencies=auth)
    def query_model(name: str, body: ModelQueryIn, request: Request) -> dict[str, Any]:
        """A few of the model's columns: grouped by `dimensions`, with `measures` ({field, agg}) that count
        each table's row once however many rows it was joined to. What a visualization asks for."""
        row = get_model_row(name)

        def go() -> dict[str, Any]:
            asked = ask_model(request, row, body.dimensions, [{"field": m.field, "agg": m.agg, "as": m.as_} for m in body.measures],
                              [f.model_dump() for f in body.filters], [o.model_dump() for o in body.order], max(1, min(body.limit, MAX_LIMIT)))
            result = asked["result"]
            return {"columns": result.columns, "rows": [[_json_safe(v) for v in r] for r in result.rows],
                    "row_count": len(result.rows), "truncated": result.truncated, "limit": body.limit,
                    "elapsed_ms": result.elapsed_ms, "sql": asked["sql"], "as_of": asked["as_of"]}
        return model_call(go)

    # -- reading the data from elsewhere: Power BI and Excel (odata.py), AI assistants (mcp.py) ------------

    def reader(request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)] = None) -> None:
        """Whoever a data key was made by: as a password (Power BI's Basic sign-in), a bearer token or ?key=. A
        sign-in or the API token works too. A key opens only this, and stops working when its owner may not sign in."""
        scheme, _, rest = request.headers.get("authorization", "").partition(" ")
        given = credentials.credentials if credentials else request.query_params.get("key", "")
        if scheme.lower() == "basic":
            try:
                given = base64.b64decode(rest.strip(), validate=True).decode().partition(":")[2]
            except ValueError:
                given = "not a key"
        ask_again = {"WWW-Authenticate": 'Basic realm="eyetable", charset="UTF-8"'}
        if not given:
            raise HTTPException(401, "sign in with your email and a data key", headers=ask_again)
        if credentials and not given.startswith(DATA_KEY_PREFIX):
            authorized(request, credentials)
            return
        email = store.whose_data_key(given) if given.startswith(DATA_KEY_PREFIX) else None
        role = signin.role_of(email) if email else None
        if role is None:
            auth_failures.hit(client_ip(request))
            raise HTTPException(401, "that data key doesn't work; make another on the eyetable page", headers=ask_again)
        access = directory.access_of(email, role)
        request.state.user, request.state.role = email, role
        request.state.scope = access_mod.Scope(store, access) if access.limited else None

    def key_owner(request: Request) -> str:
        email = user_of(request) or ""
        if "@" not in email:
            raise HTTPException(409, "a data key reads as the person who made it: sign in as yourself to make one")
        return email

    @app.get("/api/data-keys", dependencies=auth)
    def list_data_keys(request: Request) -> dict[str, Any]:
        """Your data keys (not the keys themselves, which aren't kept), and the addresses they open."""
        root = str(request.url.replace(path=prefix, query=""))
        return jsonable_encoder({"keys": store.list_data_keys(key_owner(request)), "odata": f"{root}/api/odata", "mcp": f"{root}/api/mcp"})

    @app.post("/api/data-keys", dependencies=auth)
    def add_data_key(body: DataKeyIn, request: Request) -> dict[str, Any]:
        """A key that reads the models and tables you see, as you, and does nothing else. Shown this once."""
        email = key_owner(request)
        if len(store.list_data_keys(email)) >= 20:
            raise HTTPException(409, "you have 20 data keys; remove one you no longer use")
        return {"key": store.add_data_key(email, body.name.strip())}

    @app.delete("/api/data-keys/{key_id}", dependencies=auth)
    def remove_data_key(key_id: int, request: Request) -> dict[str, Any]:
        if not store.remove_data_key(key_owner(request), key_id):
            raise HTTPException(404, "you have no such data key")
        return {"removed": key_id}

    def readable_things(request: Request) -> list[dict[str, Any]]:
        """Every model and loaded table the person sees: {name, kind, row (asked like a model), columns or None}."""
        out, taken = [], set()
        scope = scope_of(request)
        for r in store.list_models():
            limits = limits_of(request, r)
            if limits or limits is None and sees_all_tables(request, r):
                out.append({"name": odata.safe(r.name, taken), "kind": "model", "row": r, "sees": audit.rows_said(limits) if limits else "every row"})
        for src in sorted(store.list_sources(), key=lambda s: s.name):
            destination = (src.config or {}).get("destination") or "eyetable"
            if scope is not None and (destination != "eyetable" or not scope.source(src.name)):
                continue
            tables = access_mod._tables(store, src)
            for ref in tables:
                out.append({"name": odata.safe(src.name if len(tables) == 1 else ref.rsplit(".", 1)[-1], taken), "kind": "table",
                            "sees": "every row", "ref": ref, "destination": destination})
        return out

    def with_columns(things: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The same, each with the columns people use; one that can't be read now is left out."""
        by_db: dict[str, dict[str, list[dict[str, str]]]] = {}
        out = []
        for t in things:
            try:
                if t["kind"] == "model":
                    model = model_of(t)
                    columns = [{"name": f["name"], "type": f["type"], "kind": f["kind"]} for f in model["fields"] if not f["hidden"] and not f["system"]]
                else:
                    if t["destination"] not in by_db:
                        from eyetable import destquery

                        listed = queries.tables() if t["destination"] == "eyetable" else destquery.schema(store, t["destination"])["tables"]
                        by_db[t["destination"]] = {x["table"].lower(): x["columns"] for x in listed}
                    found = by_db[t["destination"]]
                    _, _, db_store = model_db(t["destination"])
                    schema, name = db_store.split(t["ref"])
                    raw = next((found[k] for k in (t["ref"].lower(), name.lower(), f"{schema}.{name}".lower()) if k in found), None)
                    if raw is None:  # not loaded yet
                        continue
                    columns = [{"name": c["name"], "type": c["type"], "kind": modeling.kind_of(c["type"])} for c in raw
                               if not modeling.SYSTEM.match(c["name"])]
            except (HTTPException, modeling.ModelError, QueryError):
                log.info("%s can't be read now, so it's left out", t["name"], exc_info=True)
                continue
            out.append({**t, "columns": columns})
        return out

    def model_of(t: dict[str, Any]) -> dict[str, Any]:
        """A model, compiled; or a table's current rows as a model of one table, its columns under their own names."""
        if t["kind"] == "model":
            model = compile_model(t["row"].sql, t["row"].destination)
            untyped = [f for f in model["fields"] if not f["type"] and not f["hidden"]]
            if untyped:  # calculations: what they come to says what they are
                sql = modeling.export_sql(model, model["dialect"], [f["name"] for f in untyped])
                rows = model_run(sql, t["row"].destination, 200, 30).rows
                for i, f in enumerate(untyped):
                    seen = [r[i] for r in rows if r[i] is not None]
                    if seen and all(isinstance(v, bool) for v in seen):
                        f.update(type="boolean", kind="boolean")
                    elif seen and all(isinstance(v, (int, float, decimal.Decimal)) and not isinstance(v, bool) for v in seen):
                        f.update(type="numeric", kind="number")
            return model
        _, _, db_store = model_db(t["destination"])
        view = db_store.current_view(t["ref"])
        schema, name = db_store.split(view if db_store.table_exists(view) or view_exists(db_store, view) else t["ref"])
        dialect = db_store.db.dialect.name
        written = modeling.SQLGLOT_DIALECT.get(dialect, dialect)
        columns = [c["name"] for c in db_store.columns(db_store.ref(schema, name))]
        tree = sqlglot.exp.select(*[sqlglot.exp.alias_(sqlglot.exp.column(c, table="t", quoted=True), sqlglot.exp.to_identifier(c, quoted=True))
                                    for c in columns]).from_(sqlglot.exp.alias_(sqlglot.exp.table_(name, db=schema, quoted=True), "t", table=True))
        t["row"] = SimpleNamespace(name=f"table:{t['destination']}:{t['ref']}", sql=tree.sql(dialect=written), destination=t["destination"], limit_by=None)
        return compile_model(t["row"].sql, t["destination"])

    def view_exists(db_store: Any, ref: str) -> bool:
        import sqlalchemy as sa

        schema, name = db_store.split(ref)
        return name in sa.inspect(db_store.db).get_view_names(schema=schema)

    def thing_named(request: Request, name: str) -> dict[str, Any]:
        found = next((t for t in readable_things(request) if t["name"].lower() == name.strip().lower()), None)
        ready = with_columns([found]) if found else []
        if not ready:
            raise HTTPException(404, f"there's no model or table named {name}, or you don't see it")
        return ready[0]

    @app.post("/api/mcp", dependencies=[Depends(reader)])
    def mcp_endpoint(request: Request, body: Annotated[Any, Body()] = None) -> Any:
        """The MCP server (mcp.py): an AI assistant asks the models and tables its person sees."""
        class Data:
            things = staticmethod(lambda: with_columns(readable_things(request)))
            thing = staticmethod(lambda name: thing_named(request, name))

            @staticmethod
            def ask(thing, dimensions, measures, filters, order, limit):
                if thing["kind"] == "table":
                    model_of(thing)
                got = ask_model(request, thing["row"], dimensions, measures, filters, order, limit)
                r = got["result"]
                return {"columns": r.columns, "rows": [[_json_safe(v) for v in x] for x in r.rows], "more_rows": r.truncated,
                        "as_of": got["as_of"]}

        def problem(exc: Exception) -> str | None:
            if isinstance(exc, HTTPException):
                return str(exc.detail)
            return str(exc) if isinstance(exc, (modeling.ModelError, QueryError)) else None

        messages = body if isinstance(body, list) else [body]
        if not messages or len(messages) > 20:
            raise HTTPException(400, "send one JSON-RPC request, or up to 20")
        answers = [a for a in (mcp.answer(m, Data, __version__, problem) for m in messages) if a is not None]
        if not answers:
            return Response(status_code=202)
        return JSONResponse(jsonable_encoder(answers if isinstance(body, list) else answers[0]))

    exporting = threading.BoundedSemaphore(4)

    @app.get("/api/odata", dependencies=[Depends(reader)])
    @app.get("/api/odata/{rest:path}", dependencies=[Depends(reader)])
    def odata_feed(request: Request, rest: str = "") -> Any:
        """The OData feed (odata.py): what there is, $metadata, and each model's or table's rows."""
        root = str(request.url.replace(path=f"{prefix}/api/odata", query=""))
        version = {"OData-Version": "4.0"}
        rest = rest.strip("/")

        def refuse(status: int, message: str) -> JSONResponse:
            return JSONResponse({"error": {"code": str(status), "message": message}}, status_code=status, headers=version)

        if not rest:
            return JSONResponse({"@odata.context": f"{root}/$metadata", "value": [
                {"name": t["name"], "kind": "EntitySet", "url": t["name"]} for t in with_columns(readable_things(request))]}, headers=version)
        if rest == "$metadata":
            return Response(odata.metadata([(t["name"], odata.properties(t["columns"])) for t in with_columns(readable_things(request))]),
                            media_type="application/xml", headers=version)
        name, _, more = rest.partition("/")
        if more not in ("", "$count") or "(" in name:
            return refuse(501, "that part of OData isn't supported")
        try:
            thing = thing_named(request, name)
            props = odata.properties(thing["columns"])
            asked = odata.question({k: v for k, v in request.query_params.items() if k != "key"}, props)
            model, row = model_of(thing), thing["row"]
            limits, dialect = limits_of(request, row), model["dialect"]
            scope = scope_of(request) if sees_all_tables(request, row) else None
            columns = [p["column"] for p in asked["props"]] or [props[0]["column"]]
            whole = list(row.limit_by or [])
            sql = modeling.export_sql(model, dialect, columns, asked["where"], limits, asked["order"], bool(asked["skip"]), whole)
            total = None
            if more or asked["count"]:
                rows = modeling.export_sql(model, dialect, whole or columns[:1], asked["where"], limits, whole=whole or columns[:1])
                total = run_model_sql(f"SELECT COUNT(*) AS n FROM ({rows}) q", row.destination, 1, scope).rows[0][0]
        except odata.ODataError as exc:
            return refuse(exc.status, str(exc))
        except HTTPException as exc:
            return refuse(exc.status_code, str(exc.detail))
        except (modeling.ModelError, QueryError) as exc:
            return refuse(400, str(exc))
        if more:
            return Response(str(total), media_type="text/plain", headers=version)
        if not exporting.acquire(timeout=20):
            return refuse(503, "several big reads are running; try again in a minute")

        def read(sink: Any) -> None:
            most = (asked["skip"] + asked["top"]) if asked["top"] is not None else 10**12
            if row.destination == "eyetable":
                queries.run(sql, most, file_aliases(scope), scope.tables() if scope else None, most=10**12, timeout_s=cubes.BUILD_TIMEOUT_S, sink=sink)
            else:
                from eyetable import destquery

                destquery.run(store, row.destination, sql, most, cubes.BUILD_TIMEOUT_S, most=10**12, sink=sink)

        head = {"@odata.context": f"{root}/$metadata#{thing['name']}", **({"@odata.count": total} if total is not None else {})}
        names, types = [p["name"] for p in asked["props"]], [p["edm"] for p in asked["props"]]

        def lines(rows: list[Any], first: int) -> str:
            return ",".join(odata.write_row(names, types, r, first + i) for i, r in enumerate(rows))

        return StreamingResponse(exports.stream(read, json.dumps(head)[:-1] + ', "value": [', lines, "]}", asked["skip"], exporting.release),
                                 media_type="application/json;odata.metadata=minimal", headers=version)

    # -- jump boxes: SSH hosts database sources can be reached through (see jumpbox.py) --------

    def jumps_used(name: str) -> list[str]:
        return sorted([s.name for s in store.list_sources() if (s.config or {}).get("jump") == name]
                      + [f"destination {d.id}" for d in store.list_destinations() if (d.config or {}).get("jump") == name])

    def jump_call(fn: Callable[[], Any]) -> Any:
        try:
            return jsonable_encoder(fn())
        except jumpbox.JumpError as exc:
            raise HTTPException(exc.status if exc.status != 401 else 400, str(exc)) from None

    def jump_view(name: str) -> dict[str, Any]:
        return jumps.describe(store.get_jump_host(name), jumps_used(name))

    @app.get("/api/jumps", dependencies=auth)
    def list_jumps(request: Request) -> list[dict[str, Any]]:
        """The jump boxes, each with its public key (for authorized_keys) and what goes through it."""
        if scope_of(request) is not None:
            return []
        return jump_call(lambda: [jumps.describe(r, jumps_used(r.name)) for r in store.list_jump_hosts()])

    @app.post("/api/jumps", dependencies=auth)
    def add_jump(body: JumpIn) -> dict[str, Any]:
        """A new jump box, with a key pair of its own; put its public key in authorized_keys, then test it."""
        def go():
            jumps.add(body.name, body.host, body.port, body.username)
            return jump_view(body.name.strip().lower())
        return jump_call(go)

    @app.put("/api/jumps/{name}", dependencies=auth)
    def change_jump(name: str, body: JumpIn) -> dict[str, Any]:
        """Change its host, port or user (another host or port means checking its host key again)."""
        return jump_call(lambda: (jumps.change(name, body.host, body.port, body.username), jump_view(name))[1])

    @app.post("/api/jumps/{name}/test", dependencies=auth)
    def test_jump(name: str, body: JumpTestIn | None = None) -> dict[str, Any]:
        """Connect and sign in; the first time, it answers with the host key fingerprint to check."""
        body = body or JumpTestIn()
        return jump_call(lambda: jumps.test(name, body.host, body.port))

    @app.post("/api/jumps/{name}/trust", dependencies=auth)
    def trust_jump(name: str, body: JumpTrustIn) -> dict[str, Any]:
        """Trust the jump box's host key, once its fingerprint has been checked on the jump box itself."""
        return jump_call(lambda: (jumps.trust(name, body.fingerprint), jump_view(name))[1])

    @app.post("/api/jumps/{name}/new-key", dependencies=auth)
    def rekey_jump(name: str) -> dict[str, Any]:
        """A new key pair: the old public key stops working once it's taken out of authorized_keys."""
        return jump_call(lambda: (jumps.rekey(name), jump_view(name))[1])

    @app.delete("/api/jumps/{name}", dependencies=auth)
    def remove_jump(name: str) -> dict[str, Any]:
        return jump_call(lambda: (jumps.remove(name, jumps_used(name)), {"removed": name})[1])

    @app.put("/api/sources/{name}/jump", dependencies=auth)
    def source_jump(name: str, body: SourceJumpIn) -> dict[str, Any]:
        """Reach a database source through a jump box from its next connection on, or directly again."""
        src = get_source(name)
        if src.type != "dbtable":
            raise HTTPException(400, "only database sources can go through a jump box")
        jump = (body.jump or "").strip() or None
        if jump:
            jump_call(lambda: jumps.jump(jump))
        config = {k: v for k, v in src.config.items() if k != "jump"}
        if jump:
            config["jump"] = jump
        store.save_source(name, src.type, config)
        return jsonable_encoder({"source": source_summary(store.get_source(name)),
                                 "note": f"{name} now connects through the jump box {jump}." if jump
                                 else f"{name} now connects to its database directly."})

    @app.put("/api/sources/{name}/destination", dependencies=auth)
    def route_source(name: str, body: RouteIn) -> dict[str, Any]:
        """Send a source's data to another destination from its next load on. Its tables already in the
        old destination stay there, untouched; the next load makes them in the new one (a full load)."""
        src = get_source(name)
        dest = dest_call(lambda: dests.get(body.destination.strip()))
        old = (src.config or {}).get("destination") or "eyetable"
        if dest["id"] == old:
            return {"source": jsonable_encoder(source_summary(src)), "note": f"{name} already loads into {old}"}
        config = {k: v for k, v in src.config.items() if k != "destination"}
        if dest["id"] != "eyetable":
            config["destination"] = dest["id"]
        store.save_source(name, src.type, config)
        moved = store.get_source(name)
        return jsonable_encoder({
            "source": source_summary(moved),
            "note": (f"{name} now loads into {dest['id']} ({dest['kind']}, {dest['database'] or dest['server']}"
                     f"{', schema ' + dest['schema'] if dest['schema'] else ''}). Its next load makes its tables there, "
                     f"in full; what it loaded into {old} stays there until you drop it."),
        })

    @app.delete("/api/destinations/{dest_id}", dependencies=auth)
    def remove_destination(dest_id: str) -> dict[str, Any]:
        return dest_call(lambda: {"removed": dests.remove(dest_id)})

    # -- views and procedures saved from the query window (see authoring.py) --------

    def authored(fn: Callable[[], Any]) -> Any:
        from eyetable.authoring import AuthorError

        if author is None:
            raise HTTPException(503, "saving views and procedures isn't set up: set EYETABLE_AUTHOR_DATABASE_URL in "
                                     ".env, run scripts/setup-postgres.ps1 as an administrator, and restart eyetable")
        try:
            return jsonable_encoder(fn())
        except AuthorError as exc:
            raise HTTPException(exc.status, str(exc)) from None

    @app.get("/api/objects", dependencies=auth)
    def list_objects(request: Request) -> dict[str, Any]:
        """The saved views and procedures, or why saving isn't available."""
        if author is None or author.problem:
            return {"ready": False, "schema": author.schema if author else None, "objects": [],
                    "problem": author.problem if author else "saving views and procedures isn't set up (see the README)"}
        scope = scope_of(request)
        if scope is not None:  # to look at, not to save: a procedure runs with rights that see everything
            readable = queries.readable(scope.tables())
            return authored(lambda: {"ready": False, "schema": author.schema, "problem": "ask a power user to save a view",
                                     "objects": [o.as_dict() for o in author.objects() if o.kind == "view" and o.ref in readable]})
        return authored(lambda: {"ready": True, "schema": author.schema, "problem": None,
                                 "objects": [o.as_dict() for o in author.objects()]})

    @app.post("/api/objects/kind", dependencies=auth)
    def object_kind(body: QueryIn) -> dict[str, Any]:
        """Whether the SQL would be saved as a view or a procedure (or is a CREATE statement to deploy)."""
        from eyetable.authoring import definition_target, kind_for

        target = definition_target(body.sql)
        return {"kind": kind_for(body.sql), "deploy": bool(target), "target": target[2] if target else None}

    @app.post("/api/objects", dependencies=auth)
    def save_object(body: SaveObjectIn) -> dict[str, Any]:
        """Save the SQL as a view, or a procedure when it can't be one."""
        return authored(lambda: author.save(body.name.strip(), body.sql, file_aliases(), body.replace))

    @app.post("/api/objects/deploy", dependencies=auth)
    def deploy_object(body: DeployIn) -> dict[str, Any]:
        """Run an edited CREATE [OR REPLACE] VIEW / PROCEDURE statement."""
        return authored(lambda: author.deploy(body.sql))

    @app.get("/api/objects/{name}", dependencies=auth)
    def get_object(name: str) -> dict[str, Any]:
        """A saved object's CREATE OR REPLACE statement, to edit in the query window."""
        return authored(lambda: author.definition(name))

    @app.post("/api/objects/{name}/call", dependencies=auth)
    def call_object(name: str) -> dict[str, Any]:
        """Run a saved procedure."""
        out = authored(lambda: author.call(name))
        store.stale_models()  # it may have changed a table a model is made of
        return out

    @app.delete("/api/objects/{name}", dependencies=auth)
    def drop_object(name: str) -> dict[str, Any]:
        return authored(lambda: {"dropped": author.drop(name).as_dict()})

    def sheet_error(exc: SheetError) -> HTTPException:
        # 403 tells the page that signing in with Google (again) may get past this.
        return HTTPException(403 if exc.needs_sign_in else 400, str(exc))

    @app.post("/api/gsheets/inspect", dependencies=auth)
    def inspect_gsheet(body: SheetIn) -> dict[str, Any]:
        """The tabs of a Google Sheet and the source each would become. Changes nothing."""
        try:
            load = engine.plan_gsheet(sheet_fetch(body.url, sign_ins(body)))
        except SheetError as exc:
            raise sheet_error(exc) from None
        return jsonable_encoder(load)

    def problem(exc: ValueError) -> HTTPException:
        """A refusal for the page: a needed Microsoft sign-in says for whom, so the page can offer it."""
        if isinstance(exc, entra.EntraSignInNeeded):
            return HTTPException(409, {"message": str(exc), "entra": exc.request})
        if isinstance(exc, jumpbox.JumpError):
            return HTTPException(exc.status if exc.status != 401 else 400, str(exc))
        return HTTPException(400, str(exc).strip("'\""))

    @app.post("/api/entra/sign-in", dependencies=auth)
    def entra_sign_in(body: EntraSignInIn) -> dict[str, Any]:
        """Start a Microsoft sign-in: you enter the code it returns at its verification address."""
        if not re.fullmatch(r"https://login\.microsoftonline\.com/[A-Za-z0-9.\-]+", body.authority) \
                or not re.fullmatch(r"https://[A-Za-z0-9.\-]+/\.default", body.scope):
            raise HTTPException(400, "that isn't a Microsoft sign-in eyetable makes")
        try:
            return jsonable_encoder(entra_tokens.start(body.username, body.scope, body.authority))
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.get("/api/entra/sign-in/{flow_id}", dependencies=auth)
    def entra_sign_in_status(flow_id: str) -> dict[str, Any]:
        try:
            return jsonable_encoder(entra_tokens.status(flow_id))
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\"")) from None

    groups = group_runner or GroupRunner(engine, sheet_fetch=lambda url, google_token=None: sheet_fetch(url, google_token))
    if groups.queue is None:
        groups.queue = load_queue  # group, tag and scheduled runs show in the page's Load queue

    def get_group(group_id: int):
        try:
            return store.get_group(group_id)
        except GroupNotFound:
            raise HTTPException(404, f"no group {group_id}") from None

    @app.get("/api/groups", dependencies=auth)
    def list_groups(request: Request) -> list[dict[str, Any]]:
        scope = scope_of(request)
        return jsonable_encoder([group_view(g, scope) for g in store.list_groups()
                                 if scope is None or sees_members(scope, g.members)])

    def group_view(group, scope: access_mod.Scope | None) -> dict[str, Any]:
        out = groups.summary(group)
        if scope is not None and out["last_run"] and not runs_seen([out["last_run"]], scope):
            out["last_run"] = None  # it loaded something they don't see
        return out

    def runs_seen(runs: list, scope: access_mod.Scope | None) -> list:
        return [r for r in runs if scope is None or all(scope.source(str(x.get("source"))) for x in r.results)]

    def members_allowed(request: Request, members: list[str]) -> None:
        scope = scope_of(request)
        if scope is not None and not sees_members(scope, [m.strip() for m in members if m.strip()]):
            raise HTTPException(403, "pick only sources and tags whose data you see")

    @app.post("/api/groups", dependencies=auth)
    def create_group(body: GroupIn, request: Request) -> dict[str, Any]:
        members_allowed(request, body.members)
        try:
            group = groups.create(body.name, body.members, body.schedule, body.enabled, body.notify)
        except ValueError as exc:  # includes ScheduleError
            raise HTTPException(400, str(exc).strip("'\"")) from None
        return jsonable_encoder(groups.summary(group))

    @app.put("/api/groups/{group_id}", dependencies=auth)
    def update_group(group_id: int, body: GroupIn, request: Request) -> dict[str, Any]:
        get_group(group_id)
        members_allowed(request, body.members)
        try:
            group = groups.update(group_id, body.name, body.members, body.schedule, body.enabled,
                                  body.notify if "notify" in body.model_fields_set else KEEP)
        except ValueError as exc:
            raise HTTPException(400, str(exc).strip("'\"")) from None
        return jsonable_encoder(groups.summary(group))

    @app.delete("/api/groups/{group_id}", dependencies=auth)
    def delete_group(group_id: int) -> dict[str, Any]:
        get_group(group_id)
        if groups.is_running(group_id):
            raise HTTPException(409, "the group is running; delete it when the run finishes")
        store.delete_group(group_id)
        return {"deleted": group_id}

    @app.post("/api/notify/test", dependencies=auth)
    def notify_test(body: NotifyTestIn) -> dict[str, Any]:
        """Send a test email to the addresses, so the Groups panel can check email works before a run."""
        try:
            to = notify.parse_recipients(body.to)
        except notify.NotifyError as exc:
            raise HTTPException(400, str(exc)) from None
        if not to:
            raise HTTPException(400, "give at least one email address")
        if groups.mailer is None:
            raise HTTPException(409, "email isn't set up on the eyetable server: set EYETABLE_SMTP_HOST (and the "
                                     "other EYETABLE_SMTP_ settings) in .env and restart it")
        try:
            groups.mailer.send(to, *notify.test_message())
        except Exception as exc:
            raise HTTPException(502, "not sent: " + notify.describe_error(exc)) from None
        return {"sent_to": to}

    @app.post("/api/groups/{group_id}/run", dependencies=auth, status_code=202)
    def run_group(group_id: int, body: ReloadIn | None = None) -> dict[str, Any]:
        """Start reloading every source in the group; poll /api/group-runs/{run_id} for progress."""
        get_group(group_id)
        try:
            run_id = groups.run(group_id, "manual", google_token=sign_ins(body),
                                incremental=bool(body and body.incremental))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"run_id": run_id}

    @app.get("/api/group-runs/{run_id}", dependencies=auth)
    def group_run(run_id: int) -> dict[str, Any]:
        try:
            return jsonable_encoder(store.get_group_run(run_id))
        except LookupError:
            raise HTTPException(404, f"no group run {run_id}") from None

    @app.get("/api/groups/{group_id}/runs", dependencies=auth)
    def group_runs(group_id: int, request: Request, limit: int = 10) -> list[dict[str, Any]]:
        get_group(group_id)
        return jsonable_encoder(runs_seen(store.list_group_runs(group_id, max(1, min(limit, 100))), scope_of(request)))

    # -- background jobs (loads that can outlast a web request) ------------------
    jobs: dict[str, dict[str, Any]] = {}
    jobs_lock = threading.Lock()
    job_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="eyetable-job")

    def start_job(kind: str, work: Callable[[], Any], by: str | None = None) -> str:
        job_id = secrets.token_hex(8)
        with jobs_lock:
            for old in [k for k, j in jobs.items() if j["status"] != "running"][:-50]:  # keep the latest 50
                del jobs[old]
            jobs[job_id] = {"id": job_id, "kind": kind, "status": "running", "started_at": dt.datetime.now(dt.timezone.utc),
                            "finished_at": None, "result": None, "error": None, "by": by}

        def run() -> None:
            try:
                result, status, error = work(), "succeeded", None
            except Exception as exc:
                result, status, error = None, "failed", str(exc).strip("'\"") or type(exc).__name__
            with jobs_lock:
                jobs[job_id].update(status=status, result=result, error=error, finished_at=dt.datetime.now(dt.timezone.utc))

        job_pool.submit(run)
        return job_id

    @app.get("/api/jobs/{job_id}", dependencies=auth)
    def job(job_id: str) -> dict[str, Any]:
        with jobs_lock:
            found = jobs.get(job_id)
            if found is None:
                raise HTTPException(404, "no such job (eyetable may have restarted)")
            return jsonable_encoder(dict(found))

    # -- the load queue (loadqueue.py): reloads in the background, with progress ----
    @app.post("/api/queue", dependencies=auth, status_code=202)
    def queue_load(body: QueueIn, request: Request) -> dict[str, Any]:
        """Queue a full or incremental reload of a source, or of one of its tables."""
        if scope_of(request) is not None and not scope_of(request).source(body.source):
            raise HTTPException(404, f"no source named {body.source!r}")
        get_source(body.source)
        try:
            item, added = load_queue.add(body.source, body.table, body.incremental, sign_ins(body),
                                         by=user_of(request))
        except ValueError as exc:  # includes IncrementalProblem
            raise HTTPException(400, str(exc).strip("'\"")) from None
        return jsonable_encoder({"item": item, "added": added})

    @app.get("/api/queue", dependencies=auth)
    def list_queue(request: Request) -> dict[str, Any]:
        scope = scope_of(request)
        return jsonable_encoder({"items": [i for i in load_queue.list() if scope is None or scope.source(i["source"])]})

    @app.get("/api/runs", dependencies=auth)
    def search_runs(request: Request, source: str | None = None, since: dt.datetime | None = None, until: dt.datetime | None = None,
                    status: str | None = None, limit: int = 200) -> dict[str, Any]:
        """Past loads (every load is recorded, whatever started it), newest first: filtered by a
        source or table name (part of it), when they started (since/until, ISO times), and status."""
        if status and status not in ("succeeded", "failed", "running", "held", "warned"):
            raise HTTPException(400, "status is succeeded, failed, running, held or warned")
        limit = max(1, min(limit, 1000))
        scope = scope_of(request)
        runs = store.search_runs(source, since, until, status, limit + 1, scope.sources if scope else None)
        return jsonable_encoder({"runs": runs[:limit], "more": len(runs) > limit})

    @app.get("/api/audit", dependencies=auth)
    def change_log(request: Request, text: str | None = None, since: dt.datetime | None = None, until: dt.datetime | None = None,
                   limit: int = 200) -> dict[str, Any]:
        """Who changed what, newest first (audit.py): as entries, and as text to copy."""
        power_only(request, "the change log")
        limit = max(1, min(limit, 5000))
        found = store.list_audit(text, since, until, limit + 1)
        return jsonable_encoder({"entries": found[:limit], "more": len(found) > limit, "text": audit.write(found[:limit])})

    @app.get("/api/lineage", dependencies=auth)
    def where_from(request: Request, table: str | None = None, model: str | None = None, column: str | None = None,
                   destination: str = "eyetable") -> dict[str, Any]:
        """Where a column of a table, view or model comes from, from its source on, as indented text
        (lineage.py). Without a column: every one of them, eyetable's own ET_ columns left out."""
        scope = scope_of(request)
        if bool(table) == bool(model):
            raise HTTPException(400, "say which table or view, or which model")
        row = get_model_row(model) if model else None
        if row is not None:
            destination = row.destination
        gone = HTTPException(404, f"there's no {'model' if model else 'table or view'} named {model or table}")
        if scope is not None and (row is not None and not sees_model(scope, row.sql, row.destination)
                                  or row is None and destination != "eyetable"):
            raise gone
        _, real, db_store = model_db(destination)

        def loads(ref: str) -> list[dict[str, Any]]:
            out = []
            for src in store.list_sources():
                if ((src.config or {}).get("destination") or "eyetable") != destination or ref not in access_mod._tables(store, src):
                    continue
                infos = [d for _, d in store.list_datasets(src.name)]
                at, last = (connection_of(src) or {}).get("label") or src.type, store.last_loaded(src.name)
                if src.type == "dbtable":
                    item = next(i for i in dbconnect.db_tables(src.config) if (i.get("target") or table_name(src.name, i["name"])) == ref)
                    infos = [d for d in infos if d.key == item["key"]]
                    at += f", {item['schema']}.{item['table']}"
                    last = store.table_loads(src.name).get(item["key"], (None,))[0]
                elif src.type == "gsheet":
                    at += f", tab {src.config.get('tab_title')}"
                elif src.type == "file":
                    uploads = [] if src.config.get("pattern") else store.list_uploads(src.name, limit=1)
                    at = f"files matching {src.config['pattern']}" if src.config.get("pattern") else \
                        f"file {uploads[0].filename}" if uploads else "file"
                elif src.type not in SINGLE_TABLE_TYPES:
                    infos = [d for d in infos if table_name(src.name, d.name) == ref]
                    at += "".join(f", {d.key}" for d in infos)
                out.append({"name": src.name, "from": at, "last": f"{last:%Y-%m-%d %H:%M} UTC" if last else None,
                            "columns": [c.name for d in infos for c in d.columns]})
            return out

        tracer = lineage.Tracer(db_store, loads, {k: real(k) for k in file_aliases()} if destination == "eyetable"
                                else destquery_aliases(destination))
        if row is not None:
            compiled = model_call(lambda: compile_model(row.sql, row.destination))
            names = [f["name"] for f in compiled["fields"] if not f["hidden"] and not f["system"]]
            trace = lambda c: tracer.field(row.name, compiled, c)  # noqa: E731
        else:
            ref = tracer.real(table)
            schema, name = db_store.split(ref)
            if schema and schema == db_store.data_schema:
                ref = name if db_store.ref(schema, name) == name else ref
            own = db_store.meta_schema and schema == db_store.meta_schema and schema != db_store.data_schema
            names = tracer.columns(ref)
            if not names or own or (scope is not None and ref not in queries.readable(scope.tables())) \
                    or (destination == "eyetable" and ref in queries._meta_tables()):
                raise gone
            trace = lambda c: tracer.column(ref, c)  # noqa: E731
        if column is not None:
            names = [n for n in names if n.lower() == column.lower()] or [n for n in names if n == column]
            if row is not None and not names:
                names = [column]
            if not names:
                raise HTTPException(404, f"{table} has no column {column}")
        else:
            names = [n for n in names if n not in lineage.OWN] or names
        try:
            text = "\n".join(lineage.write(trace(n)) for n in names[:300])
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from None
        return {"text": text + (f"\n({len(names) - 300} more columns)\n" if len(names) > 300 else ""), "columns": names}

    def destquery_aliases(destination: str) -> dict[str, str]:
        from eyetable import destquery

        return destquery.aliases(store, destination)

    def hook_caller_allowed(request: Request) -> None:
        """The webhook takes its own key (EYETABLE_HOOK_KEY), or the API token: as key=..., an
        X-Hook-Key header or a Bearer token."""
        given = request.query_params.get("key") or request.headers.get("x-hook-key") or ""
        header = request.headers.get("authorization", "")
        if not given and header.lower().startswith("bearer "):
            given = header[7:].strip()
        own = tenant.token(given) if tenant and given else None
        if own and own["role"] != "reader":
            return
        keys = [k for k in (hook_key, token) if k]
        if not given or not any(secrets.compare_digest(given.encode(), k.encode()) for k in keys):
            auth_failures.hit(client_ip(request))
            raise HTTPException(401, "missing or wrong webhook key", headers={"WWW-Authenticate": "Bearer"})

    @app.api_route("/hook", methods=["GET", "POST"], status_code=201, include_in_schema=False)
    @app.api_route("/api/hook", methods=["GET", "POST"], status_code=201)
    async def run_hook(request: Request) -> dict[str, Any]:
        """Record a run of a process outside eyetable in eyetable.runs (see eyetable.hooks): one
        row per call, from query parameters or a JSON / form body."""
        hook_caller_allowed(request)
        values: dict[str, Any] = {k: v for k, v in request.query_params.items() if k != "key"}
        if request.method == "POST":
            kind = request.headers.get("content-type", "")
            try:
                if "json" in kind:
                    body = await request.json()
                    if not isinstance(body, dict):
                        raise HTTPException(400, "send the run as a JSON object")
                    values.update(body)
                elif "form" in kind:
                    values.update({k: v for k, v in (await request.form()).items() if k != "key"})
            except ValueError:
                raise HTTPException(400, "the body isn't valid JSON") from None
        try:
            row = hooks.run_from(values)
        except hooks.HookError as exc:
            raise HTTPException(400, str(exc)) from None
        run_id = store.add_run(**row)
        log.info("webhook recorded run %s for %s", run_id, row["source"])
        return jsonable_encoder({"recorded": store.get_run(run_id)})

    @app.get("/api/queue/{item_id}/log", dependencies=auth)
    def load_log(item_id: str, after: int = 0) -> dict[str, Any]:
        """A queued load's queries, requests and steps, from entry `after` on."""
        try:
            return jsonable_encoder(load_queue.log(item_id, after))
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\"")) from None

    @app.post("/api/queue/{item_id}/retry", dependencies=auth, status_code=202)
    def retry_load(item_id: str) -> dict[str, Any]:
        """Carry on a failed load from the complete pages it kept (a new queue item)."""
        try:
            return jsonable_encoder({"item": load_queue.retry(item_id)})
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\"")) from None
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None

    @app.post("/api/queue/{item_id}/cancel", dependencies=auth)
    def cancel_load(item_id: str) -> dict[str, Any]:
        try:
            return jsonable_encoder(load_queue.cancel(item_id))
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\"")) from None

    @app.delete("/api/queue/{item_id}", dependencies=auth)
    def dismiss_load(item_id: str) -> dict[str, Any]:
        try:
            load_queue.dismiss(item_id)
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\"")) from None
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return {"ok": True}

    @app.delete("/api/queue", dependencies=auth)
    def clear_queue(request: Request) -> dict[str, Any]:
        """Take every finished load off the list."""
        scope = scope_of(request)
        if scope is not None:
            done = [i["id"] for i in load_queue.list() if scope.source(i["source"]) and i["status"] not in ("queued", "running")]
            for item_id in done:
                load_queue.dismiss(item_id)
            return {"cleared": len(done)}
        return {"cleared": load_queue.clear_finished()}

    # -- key candidates and natural keys (keys.py) ------------------------------
    TABLE_NAME = re.compile(r"^([A-Za-z0-9_]{1,63}\.)?[A-Za-z0-9_]{1,63}$")  # a table, or schema.table

    def loaded_table(table: str) -> str:
        if not TABLE_NAME.match(table) or not store.table_exists(table):
            raise HTTPException(404, f"there is no loaded table named {table}")
        return table

    @app.get("/api/tables/{table}/keys", dependencies=auth)
    def table_keys(table: str) -> dict[str, Any]:
        """A table's latest key scan, its natural key, and whether the key still holds."""
        return jsonable_encoder(keys.key_info(store, loaded_table(table)))

    @app.post("/api/tables/{table}/keys/scan", dependencies=auth, status_code=202)
    def scan_table_keys(table: str, request: Request) -> dict[str, Any]:
        """Scan a table again, in the background (a big table can take a while)."""
        loaded_table(table)
        return {"job_id": start_job("key-scan", lambda: jsonable_encoder(keys.scan_and_save(store, table)),
                                    by=user_of(request))}

    @app.put("/api/tables/{table}/key", dependencies=auth)
    def set_table_key(table: str, body: KeyIn) -> dict[str, Any]:
        """Make these columns the table's natural key; refused unless they identify every row."""
        try:
            return jsonable_encoder(keys.choose_key(store, loaded_table(table), body.columns))
        except keys.KeyProblem as exc:
            raise HTTPException(400, str(exc)) from None

    # -- file sets: a file source reading every matching file in a server folder ------
    @app.put("/api/sources/{name}/naming", dependencies=auth)
    def rename_source(name: str, body: NamingIn) -> dict[str, Any]:
        """Rename a source and/or one of its tables (schema.table). A renamed table's old copy is
        archived as <schema>_archived.<table>_<timestamp>; the next full load creates the new one."""
        get_source(name)
        try:
            done = engine.rename(name, body.name, body.table, body.new_table)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        return jsonable_encoder({**done, "summary": source_summary(store.get_source(done["source"]))})

    @app.post("/api/files/match", dependencies=auth)
    def match_files(body: FilesIn) -> dict[str, Any]:
        """The files in a folder on the server that match a pattern (before saving it to a source)."""
        try:
            files = filesets.matching_files(body.folder, body.pattern, engine.server_files)
        except filesets.FileSetProblem as exc:
            raise HTTPException(400, str(exc)) from None
        return jsonable_encoder({"files": filesets.describe_files(files), "count": len(files),
                                 "suggested_name": filesets.name_for(body.pattern) if filesets.is_pattern(body.pattern) else None})

    @app.get("/api/sources/{name}/file-location", dependencies=auth)
    def file_location(name: str) -> dict[str, Any]:
        """Where a file source's files are: its folder and pattern, or, for an uploaded file, the folder
        it was found in on this machine (same name, size and contents), if it can be found."""
        src = get_source(name)
        if src.type != "file":
            raise HTTPException(400, f"{name} isn't a file source")
        if src.config.get("pattern"):
            return {"folder": src.config.get("folder"), "pattern": src.config["pattern"], "found": "set"}
        uploads = store.list_uploads(name, limit=1)
        if not uploads:
            return {"folder": None, "pattern": None, "found": False, "searched": []}
        up = uploads[0]
        if engine.server_files is not True:  # a tenant's: the server's own folders aren't looked through
            return {"folder": None, "pattern": up.filename, "found": False, "searched": []}
        path = filesets.find_upload(up.filename, up.size_bytes, up.sha256)
        return {"folder": str(path.parent) if path else None, "pattern": path.name if path else up.filename,
                "found": bool(path), "searched": [str(r) for r in filesets.search_roots()]}

    # -- hiding a table in Sources ("commenting it out"): every load skips it --------
    @app.put("/api/tables/{table}/hidden", dependencies=auth)
    def set_hidden(table: str, body: HiddenIn) -> dict[str, Any]:
        """Hide a source's table from Sources and from every load (groups, schedules, Reload), or bring it back."""
        for src in store.list_sources():
            tables = targets.tables(src) if src.type == "dbtable" or src.type in SINGLE_TABLE_TYPES else []
            if table in tables:
                store.set_hidden(table, body.hidden)
                return jsonable_encoder({"table": table, "source": src.name, "hidden": body.hidden})
        raise HTTPException(404, f"no source loads a table named {table}")

    @app.post("/api/tables/{table}/expected", dependencies=auth)
    def table_as_expected(table: str) -> dict[str, Any]:
        """Someone has seen the table's warnings: its last load is what later ones are compared with (drift.py)."""
        engine.expect(loaded_or_planned(table))
        return {"table": table, "warnings": []}

    # -- big tables read in parts (connectors/dbtable.py read_in_parts) ----------
    def db_table_item(table: str):
        """The database source and table entry that load `table`."""
        for src in store.list_sources():
            if src.type == "dbtable":
                for item in dbconnect.db_tables(src.config):
                    if (item.get("target") or table_name(src.name, item["name"])) == table:
                        return src, item
        raise HTTPException(404, f"{table} isn't loaded from a database, so it has no parts setting")

    def split_info(table: str) -> dict[str, Any]:
        from eyetable.connectors.dbtable import split_candidates

        src, item = db_table_item(table)
        catalog = {d.key: d for _, d in store.list_datasets(src.name)}
        columns = catalog[item["key"]].columns if item["key"] in catalog else []
        split = item.get("split") or {}
        return {"table": table, "source": src.name, "column": split.get("column"), "auto": bool(split.get("auto")),
                "candidates": [] if "dynamics" in src.config else split_candidates(columns)}  # Dynamics comes in pages anyway

    @app.get("/api/tables/{table}/split", dependencies=auth)
    def get_split(table: str) -> dict[str, Any]:
        """Whether a database table loads in one query or in parts, and the columns it could be split by."""
        return split_info(table)

    @app.put("/api/tables/{table}/split", dependencies=auth)
    def put_split(table: str, body: SplitIn) -> dict[str, Any]:
        """Load this table in parts by `column` from now on, or (no column) in one query."""
        from eyetable.connectors.dbtable import _kind

        src, item = db_table_item(table)
        if body.column:
            catalog = {d.key: d for _, d in store.list_datasets(src.name)}
            types = {c.name: c.type for c in (catalog[item["key"]].columns if item["key"] in catalog else [])}
            if body.column not in types:
                raise HTTPException(400, f"{table} has no column {body.column}")
            if _kind(types[body.column]) is None:
                raise HTTPException(400, f"{body.column} holds {types[body.column]} values; choose a date, time or number column")
        engine.set_split(src.name, item["key"], body.column or None)
        return split_info(table)

    @app.put("/api/tables/{table}/incremental", dependencies=auth)
    def set_table_increment(table: str, body: IncrementIn) -> dict[str, Any]:
        """Make this column the one the table's incremental loads go by."""
        try:
            return jsonable_encoder(keys.choose_increment(store, loaded_table(table), body.column))
        except keys.KeyProblem as exc:
            raise HTTPException(400, str(exc)) from None

    @app.delete("/api/tables/{table}/incremental", dependencies=auth)
    def clear_table_increment(table: str) -> dict[str, Any]:
        return jsonable_encoder(keys.choose_increment(store, loaded_table(table), None))

    @app.put("/api/tables/{table}/history", dependencies=auth)
    def set_table_history(table: str, body: HistoryIn) -> dict[str, Any]:
        """Keep a table's history (merge loads by its natural key) or stop keeping it."""
        try:
            return jsonable_encoder(keys.choose_history(store, loaded_or_planned(table), body.on))
        except keys.KeyProblem as exc:
            raise HTTPException(400, str(exc)) from None

    def loaded_or_planned(table: str) -> str:
        if not TABLE_NAME.match(table) or not any(table in targets.tables(s) for s in store.list_sources()
                                                  if s.type == "dbtable" or s.type in SINGLE_TABLE_TYPES):
            raise HTTPException(404, f"no source loads a table named {table}")
        return table

    @app.delete("/api/tables/{table}/key", dependencies=auth)
    def clear_table_key(table: str) -> dict[str, Any]:
        try:
            return jsonable_encoder(keys.clear_key(store, loaded_table(table)))
        except keys.KeyProblem as exc:
            raise HTTPException(400, str(exc)) from None

    # -- curl commands -----------------------------------------------------------
    @app.post("/api/curl/inspect", dependencies=auth)
    def inspect_curl(body: CurlIn, request: Request) -> dict[str, Any]:
        """Check a curl command: send it once, show its first page and how it pages. Saves nothing."""
        if body.certificate or command_secret(body.curl):
            power_only(request, users_mod._CONNECT)
        try:
            result, _ = curl_plan(body.curl, engine.secret_key, client=curl_client,
                                  certificate=body.client_certificate(), network=store.network, **body.paging())
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc).strip("'\"")) from None
        out = jsonable_encoder(result)
        out["sample"] = [{k: _json_safe(v) for k, v in row.items()} for row in out["sample"]]
        return out

    @app.post("/api/curl", dependencies=auth, status_code=202)
    def load_curl(body: CurlLoadIn, request: Request) -> dict[str, Any]:
        """Make a source from a curl command and load every page, in the background."""
        if body.certificate or command_secret(body.curl) or (
                store.source_exists(body.name) and holds_secret(store.get_source(body.name).config)):
            power_only(request, users_mod._CONNECT)
        if body.mode not in ("replace", "append"):
            raise HTTPException(400, "mode must be replace or append")
        if not SOURCE_NAME.match(body.name):
            raise HTTPException(400, "source names are lowercase letters, digits and _, starting with a letter")
        if store.source_exists(body.name) and store.get_source(body.name).type != "curl":
            raise HTTPException(409, f"{body.name!r} is already a {store.get_source(body.name).type} source; pick another name")
        try:
            parse_curl(body.curl)
            certificate = body.client_certificate()
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None

        def work() -> dict[str, Any]:
            results = engine.load_curl(body.curl, body.name, body.mode, client=curl_client,
                                       certificate=certificate, **body.paging())
            failed = [r for r in results if r.status != "succeeded"]
            if failed:
                raise RuntimeError("; ".join(r.error or r.status for r in failed))
            return {"source": source_summary(store.get_source(body.name)), "rows": sum(r.rows for r in results)}

        return {"job_id": start_job("curl", work)}

    # -- database connection strings ---------------------------------------------
    @app.post("/api/db/inspect", dependencies=auth)
    def inspect_db(body: DbIn) -> dict[str, Any]:
        """Connect and list every table and view. Saves nothing; the password is never sent back."""
        try:
            prepared = dbconnect.prepare(body.connection, engine.secret_key)
            if body.jump:
                if "dynamics" in prepared.config:
                    raise ValueError("Dynamics is in Microsoft's cloud: reach it directly, not through a jump box")
                jumps.jump(body.jump)  # it exists
                prepared.config["jump"] = body.jump
            if "dynamics" in prepared.config:
                with DynamicsConnector({**prepared.config, "password": prepared.password}, network=store.network) as conn:
                    objects, warnings = conn.objects(), conn.warnings
            else:
                db_engine, warnings = dbconnect.make_engine(prepared.config, prepared.password, network=store.network)
                try:
                    objects = dbconnect.list_objects(db_engine)
                finally:
                    db_engine.dispose()
        except ValueError as exc:
            raise problem(exc) from None
        except KeyError as exc:
            raise HTTPException(400, str(exc).strip("'\"")) from None
        loaded = {
            (s.config.get("label"), item["schema"], item["table"]): s.name
            for s in store.list_sources() if s.type == "dbtable" for item in dbconnect.db_tables(s.config)
        }
        for obj in objects:
            obj["suggested_name"] = dbconnect.suggested_name(prepared.database or prepared.config.get("dynamics", {}).get("host", "").split(".")[0], obj["schema"], obj["name"])
            obj["loaded_as"] = loaded.get((prepared.label, obj["schema"], obj["name"]))
        return jsonable_encoder({
            "label": prepared.label, "server": prepared.server, "database": prepared.database,
            "warnings": prepared.warnings + warnings, "objects": objects,
        })

    @app.post("/api/db/load", dependencies=auth, status_code=202)
    def load_db(body: DbLoadIn) -> dict[str, Any]:
        """Make a source for each chosen table/view and load them, in the background."""
        if body.mode not in ("replace", "append"):
            raise HTTPException(400, "mode must be replace or append")
        try:
            dbconnect.prepare(body.connection, engine.secret_key)  # fail fast on an unusable string
            if body.jump:
                jumps.jump(body.jump)
        except ValueError as exc:
            raise problem(exc) from None
        names = [i.source for i in body.items]
        if len(set(names)) != len(names):
            raise HTTPException(400, "two of the chosen tables have the same source name")
        items = [{"schema": i.schema_, "name": i.name, "kind": i.kind, "source": i.source} for i in body.items]

        def work() -> dict[str, Any]:
            results = engine.load_db_objects(body.connection, items, body.mode, jump=body.jump)
            return {"items": results, "loaded": sum(1 for r in results if r["status"] == "succeeded"),
                    "rows": sum(r["rows"] for r in results)}

        return {"job_id": start_job("db", work)}

    @app.get("/api/google", dependencies=auth)
    def google_status() -> dict[str, Any]:
        """The Google account scheduled runs read sheets as, if any."""
        return jsonable_encoder(google.status())

    @app.post("/api/google/connect", dependencies=auth)
    def google_connect(body: GoogleCodeIn) -> dict[str, Any]:
        """Swap the page's one-time authorization code for a stored, long-lived authorization."""
        if not google.configured:
            raise HTTPException(503, "Google access for scheduled runs isn't set up on the server: set "
                                + ", ".join(google.missing_settings()) + " in .env and restart eyetable")
        try:
            return jsonable_encoder(google.connect(body.code))
        except GoogleAuthError as exc:
            raise HTTPException(400, str(exc)) from None

    @app.delete("/api/google", dependencies=auth)
    def google_disconnect() -> dict[str, Any]:
        """Revoke the stored authorization at Google and forget it."""
        google.disconnect()
        return jsonable_encoder(google.status())

    @app.post("/api/schedule/preview", dependencies=auth)
    def schedule_preview(body: ScheduleIn) -> dict[str, Any]:
        """How a schedule reads, and its next few run times (the editor shows these as you type)."""
        try:
            schedule = normalize(body.schedule)
        except ScheduleError as exc:
            raise HTTPException(400, str(exc)) from None
        return jsonable_encoder({
            "schedule": schedule,
            "text": describe(schedule),
            "next_runs": next_runs(schedule, dt.datetime.now(dt.timezone.utc), 3),
        })

    @app.post("/api/sources/{name}/reload", dependencies=auth)
    def reload(name: str, body: ReloadIn | None = None) -> dict[str, Any]:
        """Load a source's data again: replay stored files, re-fetch a sheet tab, or re-pull."""
        get_source(name)
        token_ = sign_ins(body)
        try:
            results = engine.reload_source(name, sheet_fetch=lambda url: sheet_fetch(url, token_),
                                           incremental=bool(body and body.incremental), table=body.table if body else None)
        except SheetError as exc:
            raise sheet_error(exc) from None
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc).strip("'\"")) from None
        failed = [r for r in results if r.status == "failed"]
        if failed:
            raise HTTPException(500, "; ".join(f"{r.dataset_key}: {r.error}" for r in failed))
        return jsonable_encoder({
            "source": source_summary(store.get_source(name)),
            "results": [r.__dict__ for r in results],
            "rows": sum(r.rows for r in results),
        })

    @app.post("/api/sources/{name}/sample", dependencies=auth)
    def sample_source(name: str, body: ReloadIn | None = None) -> dict[str, Any]:
        """Refresh one table's metadata and load just its first rows (a sample), so its natural key
        and incremental column can be set before its first full load. `table` picks a database
        source's table (its first by default)."""
        get_source(name)
        token_ = sign_ins(body)
        try:
            result = engine.sample_table(name, body.table if body else None,
                                         sheet_fetch=lambda url: sheet_fetch(url, token_))
        except SheetError as exc:
            raise sheet_error(exc) from None
        except (ValueError, KeyError) as exc:
            raise HTTPException(400, str(exc).strip("'\"")) from None
        if result.status == "failed":
            raise HTTPException(500, f"{result.table}: {result.error}")
        return jsonable_encoder({"source": source_summary(store.get_source(name)), "result": result.__dict__})

    @app.post("/api/sources/{name}/run", dependencies=auth, status_code=202)
    def run_source(name: str, request: Request, body: ReloadIn | None = None) -> dict[str, Any]:
        """Reload a source in the background, for a set that can outlast a web request."""
        curl_source(name)
        incremental_ = bool(body and body.incremental)

        def work() -> dict[str, Any]:
            results = engine.reload_source(name, incremental=incremental_)
            failed = [r for r in results if r.status == "failed"]
            if failed:
                raise RuntimeError("; ".join(r.error or r.status for r in failed))
            return jsonable_encoder({"source": source_summary(store.get_source(name)), "rows": sum(r.rows for r in results),
                                     "results": [r.__dict__ for r in results]})

        return {"job_id": start_job("reload", work, by=user_of(request))}

    @app.post("/api/gsheets", dependencies=auth)
    def load_gsheet(body: SheetIn) -> dict[str, Any]:
        """Load every tab of a Google Sheet into its own source "<file>_<tab>"."""
        if body.mode not in ("replace", "append"):
            raise HTTPException(400, "mode must be replace or append")
        try:
            load = engine.ingest_gsheet(body.url, body.mode, fetch=lambda url: sheet_fetch(url, sign_ins(body)))
        except SheetError as exc:
            raise sheet_error(exc) from None
        return jsonable_encoder(load)

    @app.post("/api/sources/{name}/uploads", dependencies=auth)
    def upload(
        name: str,
        file: Annotated[UploadFile, File()],
        mode: Annotated[str, Form()] = "replace",
        create: Annotated[bool, Form()] = False,
    ) -> dict[str, Any]:
        """Load a CSV into a file source: create it, or replace / append to its table."""
        if not SOURCE_NAME.match(name):
            raise HTTPException(422, "source names are lowercase letters, digits and _, starting with a letter")
        filename = Path(file.filename or "upload.csv").name
        if not filename.lower().endswith(".csv"):
            raise HTTPException(415, "only .csv files are accepted for now")
        content = file.file.read(max_upload_bytes + 1)
        if len(content) > max_upload_bytes:
            raise HTTPException(413, f"file is larger than {max_upload_bytes // (1024 * 1024)} MB")
        if create and store.source_exists(name):
            raise HTTPException(409, f"a source named {name!r} already exists")
        if not create:
            get_source(name)
        try:
            result = engine.ingest_upload(name, filename, content, mode=mode, create=create)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from None
        if result.status != "succeeded":
            raise HTTPException(500, result.error or "ingestion failed")
        src = store.get_source(name)
        return jsonable_encoder({**result.__dict__, "filename": filename, "mode": mode, "source": source_summary(src)})

    if pages_dir is not None and (pages_dir / "source_management" / "index.html").exists():
        page = pages_dir / "source_management" / "index.html"

        @app.get("/", include_in_schema=False)
        def root() -> RedirectResponse:
            return RedirectResponse("/source_management/")

        @app.get("/source_management", include_in_schema=False)
        @app.get("/source_management/", include_in_schema=False)
        def source_management() -> FileResponse:
            return FileResponse(page)

        @app.get("/source_management/admin.html", include_in_schema=False)
        def admin_page() -> FileResponse:
            """Users and customers (admins only: the page asks the API, which checks)."""
            return FileResponse(page.parent / "admin.html")

        @app.get("/source_management/promote.html", include_in_schema=False)
        def promote_page() -> FileResponse:
            """Promoting to the next tenant (the page asks the API, which checks who may)."""
            return FileResponse(page.parent / "promote.html")

        @app.get("/source_management/msal-redirect.html", include_in_schema=False)
        def msal_redirect() -> FileResponse:
            """Where Microsoft's sign-in popup returns (the page that opened it reads the result)."""
            return FileResponse(page.parent / "msal-redirect.html")

    app.state.group_runner = groups
    app.state.store, app.state.engine, app.state.author = store, engine, author

    def check_model(sql: str, destination: str) -> None:
        """Raise if a model can't run here."""
        model_call(lambda: run_model_sql(modeling.rows_sql(*(lambda m: (m, m["dialect"]))(compile_model(sql, destination))), destination, 1) and None)

    app.state.check_model = check_model

    return app
