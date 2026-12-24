"""Core storage: the Postgres database eyetable owns.

Two schemas live inside it:
  * meta schema (default `eyetable`): registered sources, the discovered
    dataset catalog, a log of every ingestion run, and every file uploaded.
  * data schema (default `eyetable_raw`): one table per ingested dataset,
    named `<source>__<dataset>`.

Every row written to a data table carries these columns, ahead of its data:
  * ET_id         bigint identity; 1 for a new table's first row, +1 per row
  * ET_timestamp  when the row was written
  * ET_source     where it came from: "<source> - <table or API endpoint>"
  * ET_run_id     the ingestion run (eyetable.runs.id) that wrote it
  * ET_TOMBSTONE  0; 1 once a full load of a history table no longer has the row's key

SQLite is accepted too (schemas are ignored) so the engine can run in tests
and quick local experiments without a Postgres server.
"""

import datetime as dt
import hashlib
import json
import secrets
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.mssql import DATETIME2 as MSSQL_DATETIME2
from sqlalchemy.schema import CreateSchema

from eyetable import drift
from eyetable.drift import Held
from eyetable.identifiers import column_name
from eyetable.models import DatasetInfo
from eyetable.network import Network
from eyetable.people import PeopleTables, make_customer_tables, make_people_tables
from eyetable.types import infer_columns, merge_kinds

JSONType = sa.JSON().with_variant(JSONB(), "postgresql")

ID_COLUMN = "ET_id"
DATA_KEY_PREFIX = "etd_"
CUBE_PREFIX = "et_cube_"  # models' kept totals (cubes.py)
TIMESTAMP_COLUMN = "ET_timestamp"
SOURCE_COLUMN = "ET_source"
RUN_ID_COLUMN = "ET_run_id"
# 0 for every row a load brings; 1 when a full load of a history table no longer has the row's key,
# so it's gone from the source (see CoreStore._merge). The row is kept, but is no longer current.
TOMBSTONE_COLUMN = "ET_TOMBSTONE"
# Data columns may not take these names (compared case-insensitively, as SQLite does).
# A history table's columns (see CoreStore._merge): which version of a row is current, and when
# each version was current from and to (datetime, no zone; current versions run to 9999-12-31).
ACTIVE_COLUMN = "ET_isCurrent"
FROM_COLUMN = "ET_fromdate"
TO_COLUMN = "ET_todate"
HISTORY_COLUMNS = (ACTIVE_COLUMN, FROM_COLUMN, TO_COLUMN)
# What they were called before (renamed in place at startup, see CoreStore._rename_history_columns)
# Every data table has a view beside it, <table>_current, of its current rows: a history table's
# ET_isCurrent = 1 rows, every row of any other table (see CoreStore.refresh_current_view).
CURRENT_VIEW_SUFFIX = "_current"
AS_OF_SUFFIX = "_as_of"  # SQL Server: <table>_as_of(@at), a history table as it was then (CoreStore.as_of_function)
OLD_HISTORY_COLUMNS = {"ET_active": ACTIVE_COLUMN, "ET_fromdt": FROM_COLUMN, "ET_todt": TO_COLUMN}
FOREVER = dt.datetime(9999, 12, 31)
# A statement set's rows say which statement brought them (eyetable.connectors.curl_source).
STATEMENT_COLUMN = "ET_statement"
RESERVED_COLUMNS = {c.lower() for c in (ID_COLUMN, TIMESTAMP_COLUMN, SOURCE_COLUMN, RUN_ID_COLUMN, TOMBSTONE_COLUMN,
                                          *HISTORY_COLUMNS)}
# Every loaded table: ET_id, then the source's own columns, then these.
META_COLUMNS = {TIMESTAMP_COLUMN: "timestamptz", SOURCE_COLUMN: "varchar", RUN_ID_COLUMN: "bigint", TOMBSTONE_COLUMN: "bigint"}


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class UTCDateTime(sa.TypeDecorator):
    """timestamptz that always comes back timezone-aware.

    Postgres does this already; SQLite stores no offset, so values written as
    UTC are tagged UTC again on the way out.
    """

    impl = sa.DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if isinstance(value, dt.datetime) and value.tzinfo is not None:
            return value.astimezone(dt.timezone.utc)
        return value

    def process_result_value(self, value, dialect):
        if isinstance(value, dt.datetime) and value.tzinfo is None:
            return value.replace(tzinfo=dt.timezone.utc)
        return value


def sa_type(kind: str | None) -> sa.types.TypeEngine:
    # On SQL Server: text is NVARCHAR(MAX) (any language), numbers keep their decimals, times DATETIME2
    return {
        "bigint": sa.BigInteger(),
        "double": sa.Double(),
        "numeric": sa.Numeric().with_variant(sa.Numeric(38, 10), "mssql"),
        "boolean": sa.Boolean(),
        "timestamp": sa.DateTime(timezone=False).with_variant(MSSQL_DATETIME2(), "mssql"),
        "timestamptz": UTCDateTime(),
        "date": sa.Date(),
        "time": sa.Time(),
        "json": JSONType,
        "binary": sa.LargeBinary(),
        "varchar": sa.String().with_variant(sa.UnicodeText(), "mssql"),
    }.get(kind or "text", sa.Text().with_variant(sa.UnicodeText(), "mssql"))


def kind_of(type_: sa.types.TypeEngine) -> str:
    """Best-effort reverse of `sa_type`, for tables that already exist."""
    if isinstance(type_, sa.Boolean):
        return "boolean"
    if isinstance(type_, sa.Integer):
        return "bigint"
    if isinstance(type_, sa.Float):
        return "double"
    if isinstance(type_, sa.Numeric):
        return "numeric"
    if isinstance(type_, sa.DateTime):
        return "timestamptz" if type_.timezone else "timestamp"
    if isinstance(type_, sa.Date):
        return "date"
    if isinstance(type_, sa.Time):
        return "time"
    if isinstance(type_, sa.JSON):
        return "json"
    if isinstance(type_, sa.LargeBinary):
        return "binary"
    if isinstance(type_, sa.String) and not isinstance(type_, sa.Text):
        return "varchar"
    return "text"


def coerce(value: Any, kind: str) -> Any:
    if value is None or kind == "json":
        return value
    if kind in ("text", "varchar"):
        if isinstance(value, (dict, list)):
            return json.dumps(value, default=str)
        if isinstance(value, bool):
            return "true" if value else "false"
        return value if isinstance(value, str) else str(value)
    if kind == "double":
        return float(value)
    return value


class SourceNotFound(LookupError):
    pass


@dataclass
class Source:
    name: str
    type: str
    config: dict[str, Any]
    created_at: dt.datetime
    updated_at: dt.datetime


@dataclass
class Upload:
    id: int
    source: str
    filename: str
    size_bytes: int
    sha256: str
    mode: str
    run_id: int | None
    uploaded_at: dt.datetime


@dataclass
class Group:
    id: int
    name: str
    members: list[str]
    schedule: dict[str, Any] | None
    enabled: bool
    next_run_at: dt.datetime | None
    created_at: dt.datetime
    updated_at: dt.datetime
    notify: str | None = None  # who gets the result of each run by email: "a@x.com, b@y.com"


@dataclass
class GroupRun:
    id: int
    group_id: int
    trigger: str  # "manual" | "schedule" | "catch-up" | "tag"
    status: str  # "running" | "succeeded" | "partial" | "failed"
    started_at: dt.datetime
    finished_at: dt.datetime | None
    results: list[dict[str, Any]]
    email: str | None = None  # whether the result was emailed: "sent to ...", or "not sent: why"


TAG_RUN_GROUP = 0  # group_runs.group_id of a run of a tag, which is no saved group


class GroupNotFound(LookupError):
    pass


@dataclass
class Run:
    id: int
    source: str
    dataset_key: str
    target_table: str
    mode: str | None  # None only for a run a webhook recorded without one
    status: str
    rows_written: int
    started_at: dt.datetime | None
    finished_at: dt.datetime | None
    error: str | None
    warnings: list[str] | None = None


def _routed(fn: Callable) -> Callable:
    """A data operation on a table: run by the store that holds it (see CoreStore.data_for)."""
    import functools

    @functools.wraps(fn)
    def run(self, table, *args, **kwargs):
        target = self.data_for(table)
        if target is not self:
            return getattr(target, fn.__name__)(table, *args, **kwargs)
        return fn(self, table, *args, **kwargs)

    return run


class CoreStore(PeopleTables):
    def __init__(self, url: str, meta_schema: str = "eyetable", data_schema: str = "eyetable_raw"):
        self.db = sa.create_engine(url)
        sqlite = self.db.dialect.name == "sqlite"
        self.meta_schema = None if sqlite else meta_schema
        self.data_schema = None if sqlite else data_schema
        self.schema_hooks: list = []  # called with each schema ensure_schema creates (QueryRunner shares it)
        self._merges = threading.local()  # the last history merge's counts, per thread (take_merge_stats)
        self._schemas_made: set[str] = set()
        self.network = Network()  # its jump boxes, Microsoft sign-ins and, for a tenant, where it may connect
        self.secret_key: str | None = None  # set by the Engine: opens destinations' stored connections
        self._routes: dict[str, str] | None = None  # table ref -> destination, for sources routed elsewhere
        self._dest_stores: dict[str, tuple[Any, "CoreStore"]] = {}

        self.metadata = sa.MetaData(schema=self.meta_schema)
        self.sources = sa.Table(
            "sources",
            self.metadata,
            sa.Column("name", sa.String(64), primary_key=True),
            sa.Column("type", sa.String(32), nullable=False),
            sa.Column("config", JSONType, nullable=False),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        self.datasets = sa.Table(
            "datasets",
            self.metadata,
            sa.Column("source", sa.String(64), primary_key=True),
            sa.Column("key", sa.Text, primary_key=True),
            sa.Column("info", JSONType, nullable=False),
            sa.Column("discovered_at", UTCDateTime(), nullable=False),
        )
        self.runs = sa.Table(
            "runs",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("source", sa.String(64), nullable=False),
            sa.Column("dataset_key", sa.Text, nullable=False),
            sa.Column("target_table", sa.Text, nullable=False),
            sa.Column("mode", sa.String(16)),  # eyetable's loads always say; a webhook's run may not
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("rows_written", sa.BigInteger, nullable=False, default=0),
            sa.Column("started_at", UTCDateTime()),  # likewise
            sa.Column("finished_at", UTCDateTime()),
            sa.Column("error", sa.Text),
            sa.Column("warnings", JSONType),  # what changed since the load before, as sentences (see drift.py)
        )
        self.groups = sa.Table(
            "groups",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(80), nullable=False, unique=True),
            sa.Column("members", JSONType, nullable=False),
            sa.Column("schedule", JSONType),
            sa.Column("enabled", sa.Boolean, nullable=False, default=True),
            sa.Column("next_run_at", UTCDateTime()),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
            sa.Column("notify", sa.Text),
        )
        self.group_runs = sa.Table(
            "group_runs",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("group_id", sa.Integer, nullable=False, index=True),
            sa.Column("trigger", sa.String(16), nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("started_at", UTCDateTime(), nullable=False),
            sa.Column("finished_at", UTCDateTime()),
            sa.Column("results", JSONType, nullable=False),
            sa.Column("email", sa.Text),
        )
        # The latest run of each tag run on its own (Run by tag), in group_runs.
        self.tag_runs = sa.Table(
            "tag_runs",
            self.metadata,
            sa.Column("tag", sa.String(40), primary_key=True),
            sa.Column("run_id", sa.Integer, nullable=False),
        )
        # One row at most: the Google account scheduled runs read sheets as. The
        # refresh token is stored encrypted (see google_auth.py).
        self.source_tags = sa.Table(
            "source_tags",
            self.metadata,
            sa.Column("source", sa.String(64), primary_key=True),
            sa.Column("tag", sa.String(40), primary_key=True),
        )
        self.google_connection = sa.Table(
            "google_connection",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("email", sa.Text, nullable=False),
            sa.Column("refresh_token", sa.Text, nullable=False),
            sa.Column("scopes", sa.Text, nullable=False),
            sa.Column("status", sa.String(16), nullable=False),
            sa.Column("error", sa.Text),
            sa.Column("connected_at", UTCDateTime(), nullable=False),
            sa.Column("last_used_at", UTCDateTime()),
        )
        make_people_tables(self, UTCDateTime)  # who may sign in, their roles and customers (people.py)
        make_customer_tables(self, UTCDateTime)
        # The databases sources can load into besides eyetable's own (see destinations.py); the
        # connection config keeps any password encrypted.
        self.destinations = sa.Table(
            "destinations",
            self.metadata,
            sa.Column("id", sa.String(40), primary_key=True),
            sa.Column("config", JSONType, nullable=False),
            sa.Column("schema_name", sa.String(63), nullable=False),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        # Jump boxes (jumpbox.py): SSH hosts a database source can be reached through, e.g. one on a
        # VPN. eyetable makes each its own key pair; the private key is kept encrypted. host_key is
        # the jump box's own key, trusted once someone has checked its fingerprint.
        self.jump_hosts = sa.Table(
            "jump_hosts",
            self.metadata,
            sa.Column("name", sa.String(40), primary_key=True),
            sa.Column("host", sa.String(255), nullable=False),
            sa.Column("port", sa.Integer, nullable=False),
            sa.Column("username", sa.String(128), nullable=False),
            sa.Column("private_key", sa.Text, nullable=False),
            sa.Column("public_key", sa.Text, nullable=False),
            sa.Column("host_key", sa.Text),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        # Models (modeling.py): joined tables saved from the query window, for visualizations. Only
        # the SQL is kept; its fields are worked out again each time, so new columns show up.
        self.models = sa.Table(
            "models",
            self.metadata,
            sa.Column("name", sa.String(63), primary_key=True),
            sa.Column("destination", sa.String(40), nullable=False),
            sa.Column("sql", sa.Text, nullable=False),
            sa.Column("description", sa.Text),
            sa.Column("api_enabled", sa.Boolean),  # its rows at GET /api/models/<name>/rows?key=...
            sa.Column("api_key", sa.Text),  # that key, encrypted
            sa.Column("api_query", JSONType),  # what it returns: {dimensions, measures}, as picked in the model window
            sa.Column("limit_by", JSONType),  # the columns people's row limits are set on (model_access)
            sa.Column("created_by", sa.String(254)),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        # Which rows of a model each person sees: [{field: [values] or null for all}, ...]; a row is
        # seen if any one of them lets it through. Nobody here (but power users) sees no rows.
        self.model_access = sa.Table(
            "model_access",
            self.metadata,
            sa.Column("model", sa.String(63), primary_key=True),
            sa.Column("email", sa.String(254), primary_key=True),
            sa.Column("rules", JSONType, nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        # Saved secrets (saved.py): one password or key, by name, for every source that uses it; encrypted
        self.saved_secrets = sa.Table(
            "saved_secrets",
            self.metadata,
            sa.Column("name", sa.String(64), primary_key=True),
            sa.Column("value", sa.Text, nullable=False),
            sa.Column("note", sa.String(200)),
            sa.Column("expires_on", sa.Date),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("changed_at", UTCDateTime(), nullable=False),  # its value, not its note
            sa.Column("changed_by", sa.String(254)),
        )
        # When each saved secret was last used, and by what ("source:erp")
        self.saved_secret_uses = sa.Table(
            "saved_secret_uses",
            self.metadata,
            sa.Column("name", sa.String(64), primary_key=True),
            sa.Column("used_by", sa.String(80), primary_key=True),
            sa.Column("last_used_at", UTCDateTime(), nullable=False),
        )
        # Keys people make for Power BI, Excel or an AI assistant to read data as them; only their hashes.
        self.data_keys = sa.Table(
            "data_keys",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("email", sa.String(254), nullable=False, index=True),
            sa.Column("name", sa.String(80), nullable=False),
            sa.Column("key_hash", sa.String(64), nullable=False, unique=True),
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("last_used_at", UTCDateTime()),
        )
        # Each model's kept totals (cubes.py): where they are, and how they were made.
        self.model_fast = sa.Table(
            "model_fast",
            self.metadata,
            sa.Column("model", sa.String(63), primary_key=True),
            sa.Column("enabled", sa.Boolean, nullable=False),
            sa.Column("keep", JSONType),  # columns to keep totals by, whatever their number of values
            sa.Column("sql", sa.Text),  # the model's, when they were made
            sa.Column("destination", sa.String(40)),
            sa.Column("state", sa.String(16)),  # working, ready or failed
            sa.Column("problem", sa.Text),
            sa.Column("stale", sa.Boolean, nullable=False),
            sa.Column("cube", JSONType),
            sa.Column("built_at", UTCDateTime()),
            sa.Column("built_run", sa.BigInteger),  # the last run whose rows are in them
            sa.Column("took_ms", sa.BigInteger),
        )
        # One row at most: the Microsoft Entra sign-ins database connections use
        # (MSAL's token cache, encrypted; see entra.py).
        self.entra_cache = sa.Table(
            "entra_cache",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("cache", sa.Text, nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        # Per loaded table: the latest key scan (see keys.py) and the natural key chosen from it.
        self.table_keys = sa.Table(
            "table_keys",
            self.metadata,
            sa.Column("table_name", sa.Text, primary_key=True),
            sa.Column("scan", JSONType),
            sa.Column("scanned_at", UTCDateTime()),
            sa.Column("key_columns", JSONType),
            sa.Column("key_set_at", UTCDateTime()),
        )
        # Per loaded table: the column incremental loads go by (see incremental.py).
        self.table_increments = sa.Table(
            "table_increments",
            self.metadata,
            sa.Column("table_name", sa.Text, primary_key=True),
            sa.Column("column_name", sa.Text, nullable=False),
            sa.Column("set_at", UTCDateTime(), nullable=False),
        )
        # Tables that keep history: loads merge into them by their natural key (see _merge) instead
        # of replacing them, keeping every version of each row.
        self.table_history = sa.Table(
            "table_history",
            self.metadata,
            sa.Column("table_name", sa.Text, primary_key=True),
            sa.Column("set_at", UTCDateTime(), nullable=False),
        )
        # Tables hidden in Sources ("commented out"): every load skips them (see Engine.reload_source).
        # Tables holding just a sample (the first rows) of their source, to set keys up before the
        # first full load; the next real load replaces the sample (see write).
        self.table_samples = sa.Table(
            "table_samples",
            self.metadata,
            sa.Column("table_name", sa.Text, primary_key=True),
            sa.Column("rows", sa.Integer, nullable=False),
            sa.Column("sampled_at", UTCDateTime(), nullable=False),
        )
        # Per loaded table: what its loads normally look like, and what to tell people about (see drift.py).
        self.table_shapes = sa.Table(
            "table_shapes",
            self.metadata,
            sa.Column("table_name", sa.Text, primary_key=True),
            sa.Column("normal", JSONType),  # the shape loads are compared with
            sa.Column("latest", JSONType),  # the last load's, which "That's expected" makes the normal one
            sa.Column("warnings", JSONType),
            sa.Column("changed_at", UTCDateTime()),
        )
        # Who changed what (see audit.py). Only ever added to.
        self.audit_log = sa.Table(
            "audit_log",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("at", UTCDateTime(), nullable=False, index=True),
            sa.Column("who", sa.String(320), nullable=False),
            sa.Column("action", sa.Text, nullable=False),
            sa.Column("was", sa.Text),
            sa.Column("sql", sa.Text),
        )
        self.hidden_tables = sa.Table(
            "hidden_tables",
            self.metadata,
            sa.Column("table_name", sa.Text, primary_key=True),
            sa.Column("hidden_at", UTCDateTime(), nullable=False),
        )
        # The environment settings sources may use as ${NAME} (credentials.py). Approved on the server
        # itself (eyetable secrets allow), never through the page.
        self.source_env = sa.Table(
            "source_env",
            self.metadata,
            sa.Column("name", sa.Text, primary_key=True),
            sa.Column("approved_at", UTCDateTime(), nullable=False),
        )
        # Small facts about the running server, such as which key it started with (vault.py).
        self.server_state = sa.Table(
            "server_state",
            self.metadata,
            sa.Column("name", sa.String(64), primary_key=True),
            sa.Column("value", sa.Text, nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        self.uploads = sa.Table(
            "uploads",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("source", sa.String(64), nullable=False, index=True),
            sa.Column("filename", sa.Text, nullable=False),
            sa.Column("size_bytes", sa.BigInteger, nullable=False),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("mode", sa.String(16), nullable=False),
            sa.Column("run_id", sa.Integer),
            sa.Column("uploaded_at", UTCDateTime(), nullable=False),
            sa.Column("content", sa.LargeBinary, nullable=False),
        )

    # -- setup -------------------------------------------------------------

    def init(self) -> None:
        """Create the schemas and metadata tables (safe to run repeatedly)."""
        with self.db.begin() as conn:
            for schema in {self.meta_schema, self.data_schema} - {None}:
                conn.execute(CreateSchema(schema, if_not_exists=True))
        self._make_source_env()
        self.metadata.create_all(self.db)
        self._add_new_columns()
        self._rename_history_columns()
        if self.db.dialect.name == "postgresql":  # runs made before webhooks could leave these out
            with self.db.begin() as conn:
                for col in ("mode", "started_at"):
                    conn.execute(sa.text(f"ALTER TABLE {self.qualified(self.ref(self.meta_schema, 'runs'))} "
                                         f"ALTER COLUMN {col} DROP NOT NULL"))

    def _make_source_env(self) -> None:
        """Make the list of settings sources may use. A database from before there was one starts with
        those its sources already use (never eyetable's own), so they keep loading."""
        from eyetable.credentials import env_refs, own_setting

        insp = sa.inspect(self.db)
        if insp.has_table("source_env", schema=self.meta_schema):
            return
        used: set[str] = set()
        if insp.has_table("sources", schema=self.meta_schema):
            used = {n for src in self.list_sources() for n in env_refs(src.config) if not own_setting(n)}
        with self.db.begin() as conn:
            self.source_env.create(conn)
            if used:
                conn.execute(sa.insert(self.source_env), [{"name": n, "approved_at": _now()} for n in sorted(used)])

    def approved_env(self) -> set[str]:
        """The environment settings sources may use as ${NAME}."""
        self._make_source_env()  # a command run before the server was restarted after an update
        with self.db.connect() as conn:
            return set(conn.execute(sa.select(self.source_env.c.name)).scalars())

    def approve_env(self, names: Iterable[str]) -> None:
        from eyetable.credentials import SecretNotAllowedError, own_setting

        names = sorted(set(names))
        own = [n for n in names if own_setting(n)]
        if own:
            raise SecretNotAllowedError(f"{', '.join(own)}: eyetable's own settings can't be approved for sources")
        new = [n for n in names if n not in self.approved_env()]
        if new:
            with self.db.begin() as conn:
                conn.execute(sa.insert(self.source_env), [{"name": n, "approved_at": _now()} for n in new])

    def disallow_env(self, name: str) -> bool:
        """Stop sources using a setting; False if it wasn't approved."""
        self._make_source_env()
        with self.db.begin() as conn:
            return bool(conn.execute(sa.delete(self.source_env).where(self.source_env.c.name == name)).rowcount)

    def get_state(self, name: str) -> str | None:
        self.server_state.create(self.db, checkfirst=True)
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.server_state.c.value).where(self.server_state.c.name == name)).scalar()

    def set_state(self, name: str, value: str) -> None:
        self.server_state.create(self.db, checkfirst=True)
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.server_state).where(self.server_state.c.name == name))
            conn.execute(sa.insert(self.server_state).values(name=name, value=value, updated_at=_now()))

    def _add_new_columns(self) -> None:
        """Columns added after a table was first made (create_all leaves existing tables as they are)."""
        inspector = sa.inspect(self.db)
        for table in (self.groups, self.group_runs, self.users, self.models, self.runs):
            have = {c["name"] for c in inspector.get_columns(table.name, schema=self.meta_schema)}
            missing = [c for c in table.columns if c.name not in have]
            if missing:
                with self.db.begin() as conn:
                    for col in missing:
                        conn.execute(sa.text(
                            f"ALTER TABLE {self.qualified(self.ref(self.meta_schema, table.name))} "
                            f"ADD COLUMN {self.db.dialect.identifier_preparer.quote(col.name)} {col.type.compile(dialect=self.db.dialect)}"))
                    if any(c is self.users.c.access for c in missing):  # everyone from before saw everything, and still does
                        conn.execute(sa.update(self.users).values(access={"all": True}))

    def _rename_history_columns(self) -> None:
        """History tables made before the columns were renamed: ET_active, ET_fromdt, ET_todt become
        ET_isCurrent, ET_fromdate, ET_todate (in place; the rows stay as they are)."""
        q = self.db.dialect.identifier_preparer.quote
        for table in sorted(self.histories()):
            if not self.table_exists(table):
                continue
            have = {c["name"] for c in self.columns(table)}
            renames = [(old, new) for old, new in OLD_HISTORY_COLUMNS.items() if old in have and new not in have]
            if renames:
                with self.db.begin() as conn:
                    for old, new in renames:
                        conn.execute(sa.text(f"ALTER TABLE {self.qualified(table)} RENAME COLUMN {q(old)} TO {q(new)}"))

    # -- sources -----------------------------------------------------------

    def save_source(self, name: str, type_: str, config: dict[str, Any]) -> None:
        self._routes = None
        now = _now()
        with self.db.begin() as conn:
            existing = conn.execute(
                sa.select(self.sources.c.created_at).where(self.sources.c.name == name)
            ).scalar()
            conn.execute(sa.delete(self.sources).where(self.sources.c.name == name))
            conn.execute(
                sa.insert(self.sources).values(
                    name=name, type=type_, config=config, created_at=existing or now, updated_at=now
                )
            )

    def get_source(self, name: str) -> Source:
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.sources).where(self.sources.c.name == name)).first()
        if row is None:
            raise SourceNotFound(f"no source named {name!r}")
        return Source(**row._mapping)

    def source_exists(self, name: str) -> bool:
        try:
            self.get_source(name)
        except SourceNotFound:
            return False
        return True

    def list_sources(self) -> list[Source]:
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.sources).order_by(self.sources.c.name)).all()
        return [Source(**r._mapping) for r in rows]

    def remove_source(self, name: str) -> None:
        self._routes = None
        """Forget a source and its catalog. Tables already ingested are kept."""
        self.get_source(name)
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.datasets).where(self.datasets.c.source == name))
            conn.execute(sa.delete(self.source_tags).where(self.source_tags.c.source == name))
            conn.execute(sa.delete(self.sources).where(self.sources.c.name == name))

    # -- tags --------------------------------------------------------------

    def set_source_tags(self, name: str, tags: list[str]) -> list[str]:
        """Replace a source's tags (already normalized: no '#', lowercase)."""
        self.get_source(name)
        tags = sorted(set(tags))
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.source_tags).where(self.source_tags.c.source == name))
            if tags:
                conn.execute(sa.insert(self.source_tags), [{"source": name, "tag": t} for t in tags])
        return tags

    def tags_by_source(self) -> dict[str, list[str]]:
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.source_tags).order_by(self.source_tags.c.tag)).all()
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r.source, []).append(r.tag)
        return out

    def sources_with_tag(self, tag: str) -> list[str]:
        with self.db.connect() as conn:
            rows = conn.execute(
                sa.select(self.source_tags.c.source).where(self.source_tags.c.tag == tag).order_by(self.source_tags.c.source)
            ).all()
        return [r.source for r in rows]

    def all_tags(self) -> list[tuple[str, int]]:
        query = (sa.select(self.source_tags.c.tag, sa.func.count())
                 .group_by(self.source_tags.c.tag).order_by(self.source_tags.c.tag))
        with self.db.connect() as conn:
            return [(r[0], r[1]) for r in conn.execute(query).all()]

    # -- catalog -----------------------------------------------------------

    def save_catalog(self, source: str, datasets: list[DatasetInfo]) -> None:
        now = _now()
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.datasets).where(self.datasets.c.source == source))
            if datasets:
                conn.execute(
                    sa.insert(self.datasets),
                    [
                        {"source": source, "key": d.key, "info": d.to_dict(), "discovered_at": now}
                        for d in datasets
                    ],
                )

    def save_dataset(self, source: str, dataset: DatasetInfo) -> None:
        """Add or refresh one entry of a source's catalog, leaving the others."""
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.datasets).where(self.datasets.c.source == source,
                                                        self.datasets.c.key == dataset.key))
            conn.execute(sa.insert(self.datasets).values(source=source, key=dataset.key, info=dataset.to_dict(),
                                                         discovered_at=_now()))

    def list_datasets(self, source: str | None = None) -> list[tuple[str, DatasetInfo]]:
        query = sa.select(self.datasets.c.source, self.datasets.c.info).order_by(
            self.datasets.c.source, self.datasets.c.key
        )
        if source is not None:
            query = query.where(self.datasets.c.source == source)
        with self.db.connect() as conn:
            rows = conn.execute(query).all()
        return [(r.source, DatasetInfo.from_dict(r.info)) for r in rows]

    # -- runs --------------------------------------------------------------

    def start_run(self, source: str, dataset_key: str, target_table: str, mode: str) -> int:
        with self.db.begin() as conn:
            result = conn.execute(
                sa.insert(self.runs).values(
                    source=source,
                    dataset_key=dataset_key,
                    target_table=target_table,
                    mode=mode,
                    status="running",
                    rows_written=0,
                    started_at=_now(),
                )
            )
            return result.inserted_primary_key[0]

    def add_run(self, source: str, target_table: str, mode: str | None, status: str, rows_written: int,
                started_at: dt.datetime | None, finished_at: dt.datetime, error: str | None,
                dataset_key: str = "webhook") -> int:
        """Record a finished run that happened outside eyetable (see eyetable.hooks)."""
        with self.db.begin() as conn:
            result = conn.execute(sa.insert(self.runs).values(
                source=source, dataset_key=dataset_key, target_table=target_table, mode=mode, status=status,
                rows_written=rows_written, started_at=started_at, finished_at=finished_at, error=error))
            return result.inserted_primary_key[0]

    def get_run(self, run_id: int) -> Run:
        with self.db.connect() as conn:
            return Run(**conn.execute(sa.select(self.runs).where(self.runs.c.id == run_id)).one()._mapping)

    def finish_run(self, run_id: int, status: str, rows_written: int, error: str | None = None,
                   warnings: list[str] | None = None) -> None:
        with self.db.begin() as conn:
            conn.execute(
                sa.update(self.runs)
                .where(self.runs.c.id == run_id)
                .values(status=status, rows_written=rows_written, finished_at=_now(), error=error, warnings=warnings or None)
            )

    def list_runs(self, source: str | None = None, limit: int = 50) -> list[Run]:
        query = sa.select(self.runs).order_by(self.runs.c.id.desc()).limit(limit)
        if source is not None:
            query = query.where(self.runs.c.source == source)
        with self.db.connect() as conn:
            return [Run(**r._mapping) for r in conn.execute(query).all()]

    def search_runs(self, text: str | None = None, since: dt.datetime | None = None, until: dt.datetime | None = None,
                    status: str | None = None, limit: int = 200, sources: set[str] | None = None) -> list[Run]:
        """Past loads, newest first: whose source or table contains `text` (any case), that
        started between `since` and `until`, with `status`, of any of `sources` (None: all)."""
        c = self.runs.c
        query = sa.select(self.runs).order_by(c.id.desc()).limit(limit)
        if text:
            like = f"%{text.strip().lower()}%"
            query = query.where(sa.or_(sa.func.lower(c.source).like(like), sa.func.lower(c.target_table).like(like)))
        when = sa.func.coalesce(c.started_at, c.finished_at)  # a webhook's run may have no start
        if since is not None:
            query = query.where(when >= since)
        if until is not None:
            query = query.where(when <= until)
        if status == "warned":  # worked, or was held back, with something to say
            query = query.where(c.warnings.is_not(None), sa.cast(c.warnings, sa.Text) != "null")
        elif status:
            query = query.where(c.status == status)
        if sources is not None:
            query = query.where(c.source.in_(sorted(sources)))
        with self.db.connect() as conn:
            return [Run(**r._mapping) for r in conn.execute(query).all()]

    # -- groups ------------------------------------------------------------

    def create_group(self, name: str, members: list[str], schedule: dict | None, enabled: bool,
                     next_run_at: dt.datetime | None) -> Group:
        now = _now()
        with self.db.begin() as conn:
            if conn.execute(sa.select(self.groups.c.id).where(self.groups.c.name == name)).first():
                raise ValueError(f"a group named {name!r} already exists")
            result = conn.execute(sa.insert(self.groups).values(
                name=name, members=members, schedule=schedule, enabled=enabled,
                next_run_at=next_run_at, created_at=now, updated_at=now,
            ))
            group_id = result.inserted_primary_key[0]
        return self.get_group(group_id)

    def update_group(self, group_id: int, **values: Any) -> Group:
        self.get_group(group_id)
        if "name" in values:
            with self.db.connect() as conn:
                clash = conn.execute(sa.select(self.groups.c.id).where(
                    self.groups.c.name == values["name"], self.groups.c.id != group_id)).first()
            if clash:
                raise ValueError(f"a group named {values['name']!r} already exists")
        with self.db.begin() as conn:
            conn.execute(sa.update(self.groups).where(self.groups.c.id == group_id).values(**values, updated_at=_now()))
        return self.get_group(group_id)

    def delete_group(self, group_id: int) -> None:
        self.get_group(group_id)
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.group_runs).where(self.group_runs.c.group_id == group_id))
            conn.execute(sa.delete(self.groups).where(self.groups.c.id == group_id))

    def get_group(self, group_id: int) -> Group:
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.groups).where(self.groups.c.id == group_id)).first()
        if row is None:
            raise GroupNotFound(f"no group with id {group_id}")
        return Group(**row._mapping)

    def list_groups(self) -> list[Group]:
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.groups).order_by(self.groups.c.name)).all()
        return [Group(**r._mapping) for r in rows]

    def due_groups(self, now: dt.datetime) -> list[Group]:
        query = sa.select(self.groups).where(
            self.groups.c.enabled.is_(True),
            self.groups.c.next_run_at.is_not(None),
            self.groups.c.next_run_at <= now,
        ).order_by(self.groups.c.next_run_at)
        with self.db.connect() as conn:
            return [Group(**r._mapping) for r in conn.execute(query).all()]

    def claim_group(self, group_id: int, expected: dt.datetime, next_run_at: dt.datetime | None) -> bool:
        """Move a due group to its next slot; False if someone else already did (no double runs)."""
        with self.db.begin() as conn:
            result = conn.execute(
                sa.update(self.groups)
                .where(self.groups.c.id == group_id, self.groups.c.next_run_at == expected)
                .values(next_run_at=next_run_at)
            )
            return result.rowcount == 1

    def start_group_run(self, group_id: int, trigger: str) -> int:
        with self.db.begin() as conn:
            result = conn.execute(sa.insert(self.group_runs).values(
                group_id=group_id, trigger=trigger, status="running", started_at=_now(), results=[],
            ))
            return result.inserted_primary_key[0]

    def start_tag_run(self, tag: str) -> int:
        run_id = self.start_group_run(TAG_RUN_GROUP, "tag")
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.tag_runs).where(self.tag_runs.c.tag == tag))
            conn.execute(sa.insert(self.tag_runs).values(tag=tag, run_id=run_id))
        return run_id

    def last_tag_runs(self) -> dict[str, GroupRun]:
        query = sa.select(self.tag_runs.c.tag, self.group_runs).join(
            self.group_runs, self.group_runs.c.id == self.tag_runs.c.run_id)
        with self.db.connect() as conn:
            rows = conn.execute(query).all()
        return {r.tag: GroupRun(**{k: v for k, v in r._mapping.items() if k != "tag"}) for r in rows}

    def update_group_run(self, run_id: int, results: list[dict[str, Any]], status: str | None = None) -> None:
        values: dict[str, Any] = {"results": results}
        if status is not None:
            values.update(status=status, finished_at=_now())
        with self.db.begin() as conn:
            conn.execute(sa.update(self.group_runs).where(self.group_runs.c.id == run_id).values(**values))

    def get_group_run(self, run_id: int) -> GroupRun:
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.group_runs).where(self.group_runs.c.id == run_id)).first()
        if row is None:
            raise LookupError(f"no group run {run_id}")
        return GroupRun(**row._mapping)

    def list_group_runs(self, group_id: int, limit: int = 20) -> list[GroupRun]:
        query = (sa.select(self.group_runs).where(self.group_runs.c.group_id == group_id)
                 .order_by(self.group_runs.c.id.desc()).limit(limit))
        with self.db.connect() as conn:
            return [GroupRun(**r._mapping) for r in conn.execute(query).all()]

    def set_group_run_email(self, run_id: int, email: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.group_runs).where(self.group_runs.c.id == run_id).values(email=email))

    def fail_stale_group_runs(self) -> int:
        """Runs left "running" by a process that stopped mid-run (call at startup)."""
        with self.db.begin() as conn:
            result = conn.execute(
                sa.update(self.group_runs).where(self.group_runs.c.status == "running")
                .values(status="failed", finished_at=_now())
            )
            return result.rowcount

    # -- destinations ----------------------------------------------------------

    def list_destinations(self) -> list[Any]:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.destinations).order_by(self.destinations.c.id)).all()

    def get_destination(self, dest_id: str) -> Any:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.destinations).where(self.destinations.c.id == dest_id)).first()

    def save_destination(self, dest_id: str, config: dict[str, Any], schema: str, replaces: str | None = None) -> None:
        """Add a destination, or change one (`replaces`: its current id, when it's renamed)."""
        self._routes = None
        self._dest_stores.pop(replaces or dest_id, None)
        now = _now()
        with self.db.begin() as conn:
            old = conn.execute(sa.select(self.destinations.c.created_at).where(
                self.destinations.c.id == (replaces or dest_id))).scalar()
            conn.execute(sa.delete(self.destinations).where(self.destinations.c.id.in_({dest_id, replaces or dest_id})))
            conn.execute(sa.insert(self.destinations).values(id=dest_id, config=config, schema_name=schema,
                                                             created_at=old or now, updated_at=now))

    def delete_destination(self, dest_id: str) -> None:
        self._routes = None
        self._dest_stores.pop(dest_id, None)
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.destinations).where(self.destinations.c.id == dest_id))

    # -- models (modeling.py) --------------------------------------------------

    def list_models(self) -> list[Any]:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.models).order_by(self.models.c.name)).all()

    def get_model(self, name: str) -> Any:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.models).where(self.models.c.name == name)).first()

    def save_model(self, name: str, destination: str, sql: str, created_by: str | None = None) -> None:
        now = _now()
        with self.db.begin() as conn:
            old = conn.execute(sa.select(self.models).where(self.models.c.name == name)).first()
            conn.execute(sa.delete(self.models).where(self.models.c.name == name))
            conn.execute(sa.insert(self.models).values(  # its API (switch and key) stays as it was
                name=name, destination=destination, sql=sql, created_by=old.created_by if old else created_by,
                api_enabled=old.api_enabled if old else False, api_key=old.api_key if old else None,
                api_query=old.api_query if old else None, limit_by=old.limit_by if old else None,
                created_at=old.created_at if old else now, updated_at=now))

    def set_model_api(self, name: str, enabled: bool, key_encrypted: str | None, query: dict[str, Any] | None) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.models).where(self.models.c.name == name)
                         .values(api_enabled=enabled, api_key=key_encrypted, api_query=query, updated_at=_now()))

    def delete_model(self, name: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.models).where(self.models.c.name == name))
            conn.execute(sa.delete(self.model_access).where(self.model_access.c.model == name))
        self.delete_model_fast(name)

    def set_model_limits(self, name: str, fields: list[str]) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.models).where(self.models.c.name == name).values(limit_by=fields or None, updated_at=_now()))

    def model_rules(self, name: str) -> dict[str, list[dict[str, Any]]]:
        """Each person's row limits on a model."""
        c = self.model_access.c
        with self.db.connect() as conn:
            return {r.email: r.rules for r in conn.execute(sa.select(self.model_access).where(c.model == name).order_by(c.email))}

    def models_for(self, email: str) -> set[str]:
        """The models someone was given rows of."""
        c = self.model_access.c
        with self.db.connect() as conn:
            return {r.model for r in conn.execute(sa.select(self.model_access).where(c.email == email.strip().lower())) if r.rules}

    def save_model_rules(self, name: str, email: str, rules: list[dict[str, Any]]) -> None:
        email, c = email.strip().lower(), self.model_access.c
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.model_access).where(c.model == name, c.email == email))
            if rules:
                conn.execute(sa.insert(self.model_access).values(model=name, email=email, rules=rules, updated_at=_now()))

    def forget_person(self, email: str) -> None:
        """Take away what someone was given here by name, so adding them again starts from nothing."""
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.model_access).where(self.model_access.c.email == email.strip().lower()))
            conn.execute(sa.delete(self.data_keys).where(self.data_keys.c.email == email.strip().lower()))

    # -- saved secrets (saved.py) ----------------------------------------------------

    def list_saved(self) -> list[dict[str, Any]]:
        """The saved secrets, without their values."""
        c = self.saved_secrets.c
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sa.select(c.name, c.note, c.expires_on, c.changed_at, c.changed_by).order_by(c.name)).mappings()]

    def saved_value(self, name: str) -> str | None:
        """A saved secret's value, still encrypted."""
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.saved_secrets.c.value).where(self.saved_secrets.c.name == name)).scalar()

    def save_saved(self, name: str, value: str | None, note: str | None, expires_on: dt.date | None, who: str | None, new: bool = False) -> None:
        now, values = _now(), {"note": note, "expires_on": expires_on}
        if value is not None:
            values.update(value=value, changed_at=now, changed_by=who)
        with self.db.begin() as conn:
            if new:
                conn.execute(sa.insert(self.saved_secrets).values(name=name, created_at=now, **values))
            else:
                conn.execute(sa.update(self.saved_secrets).where(self.saved_secrets.c.name == name).values(**values))

    def delete_saved(self, name: str) -> None:
        with self.db.begin() as conn:
            for table in (self.saved_secret_uses, self.saved_secrets):
                conn.execute(sa.delete(table).where(table.c.name == name))

    def note_saved_use(self, names: Iterable[str], used_by: str) -> None:
        u, now = self.saved_secret_uses, _now()
        with self.db.begin() as conn:
            for name in sorted(set(names)):
                this = sa.and_(u.c.name == name, u.c.used_by == used_by)
                conn.execute(sa.delete(u).where(this))
                conn.execute(sa.insert(u).values(name=name, used_by=used_by, last_used_at=now))

    def saved_uses(self) -> dict[tuple[str, str], dt.datetime]:
        with self.db.connect() as conn:
            return {(r.name, r.used_by): r.last_used_at for r in conn.execute(sa.select(self.saved_secret_uses))}

    def replace_config(self, kind: str, name: str, was: dict[str, Any], config: dict[str, Any]) -> None:
        """Change a source's or destination's config, unless someone else just has."""
        table, key = (self.sources, "name") if kind == "source" else (self.destinations, "id")
        with self.db.begin() as conn:
            row = conn.execute(sa.select(table.c.config).where(table.c[key] == name).with_for_update()).first()
            if row is None or row.config != was:
                raise ValueError(f"{name} was changed by someone else just now; try again")
            conn.execute(sa.update(table).where(table.c[key] == name).values(config=config, updated_at=_now()))

    def forget_connections(self, destinations: Iterable[str]) -> None:
        """These destinations connect afresh next time, with a password that has changed."""
        for dest_id in destinations:
            self._dest_stores.pop(dest_id, None)
            with self.db.begin() as conn:  # and in eyetable's other processes
                conn.execute(sa.update(self.destinations).where(self.destinations.c.id == dest_id).values(updated_at=_now()))

    def add_data_key(self, email: str, name: str) -> str:
        """A new key for someone; it's shown once, and only its hash is kept."""
        key = DATA_KEY_PREFIX + secrets.token_urlsafe(32)
        with self.db.begin() as conn:
            conn.execute(sa.insert(self.data_keys).values(email=email.strip().lower(), name=name, created_at=_now(),
                                                          key_hash=hashlib.sha256(key.encode()).hexdigest()))
        return key

    def list_data_keys(self, email: str) -> list[dict[str, Any]]:
        c = self.data_keys.c
        with self.db.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(
                sa.select(c.id, c.name, c.created_at, c.last_used_at).where(c.email == email.strip().lower()).order_by(c.id))]

    def remove_data_key(self, email: str, key_id: int) -> bool:
        c = self.data_keys.c
        with self.db.begin() as conn:
            return bool(conn.execute(sa.delete(self.data_keys).where(c.id == key_id, c.email == email.strip().lower())).rowcount)

    def whose_data_key(self, key: str) -> str | None:
        c, now = self.data_keys.c, _now()
        with self.db.begin() as conn:
            row = conn.execute(sa.select(self.data_keys).where(c.key_hash == hashlib.sha256(key.encode()).hexdigest())).first()
            if row is None:
                return None
            if row.last_used_at is None or (now - row.last_used_at).total_seconds() > 60:
                conn.execute(sa.update(self.data_keys).where(c.id == row.id).values(last_used_at=now))
            return row.email

    def list_model_fast(self) -> list[Any]:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.model_fast)).all()

    def get_model_fast(self, name: str) -> Any:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.model_fast).where(self.model_fast.c.model == name)).first()

    def save_model_fast(self, name: str, **values: Any) -> None:
        t = self.model_fast
        with self.db.begin() as conn:
            if not conn.execute(sa.update(t).where(t.c.model == name).values(**values)).rowcount:
                conn.execute(sa.insert(t).values(**{"model": name, "enabled": True, "stale": False, **values}))

    def stale_models(self) -> None:
        """Every model's totals are worked out again: something other than a load may have changed its tables."""
        with self.db.begin() as conn:
            conn.execute(sa.update(self.model_fast).values(stale=True))

    def delete_model_fast(self, name: str) -> None:
        kept = self.get_model_fast(name)
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.model_fast).where(self.model_fast.c.model == name))
        if kept is not None:
            self.drop_cube_tables(p["name"] for p in (kept.cube or {}).get("parts", []))

    def drop_cube_tables(self, names: Iterable[str]) -> None:
        with self.db.begin() as conn:
            for name in names:
                if name.startswith(CUBE_PREFIX):
                    conn.execute(sa.text(f"DROP TABLE IF EXISTS {self.qualified(self.ref(self.meta_schema, name))}"))

    def last_good_run(self, sources: set[str] | None) -> int:
        """The last run that loaded something: of these sources, or (None) of any."""
        c = self.runs.c
        query = sa.select(sa.func.max(c.id)).where(c.status == "succeeded")
        if sources is not None:
            query = query.where(c.source.in_(sorted(sources)))
        with self.db.connect() as conn:
            return conn.execute(query).scalar() or 0

    # -- jump boxes (jumpbox.py) ----------------------------------------------

    def list_jump_hosts(self) -> list[Any]:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.jump_hosts).order_by(self.jump_hosts.c.name)).all()

    def get_jump_host(self, name: str) -> Any:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.jump_hosts).where(self.jump_hosts.c.name == name)).first()

    def save_jump_host(self, name: str, **values: Any) -> None:
        """Add a jump box (all of host, port, username, private_key, public_key), or change some of
        its values."""
        now = _now()
        with self.db.begin() as conn:
            exists = conn.execute(sa.select(self.jump_hosts.c.name).where(self.jump_hosts.c.name == name)).first()
            if exists:
                conn.execute(sa.update(self.jump_hosts).where(self.jump_hosts.c.name == name).values(**values, updated_at=now))
            else:
                conn.execute(sa.insert(self.jump_hosts).values(name=name, **values, created_at=now, updated_at=now))

    def delete_jump_host(self, name: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.jump_hosts).where(self.jump_hosts.c.name == name))

    # -- Google connection ---------------------------------------------------

    def save_google_connection(self, email: str, refresh_token_encrypted: str, scopes: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.google_connection))
            conn.execute(sa.insert(self.google_connection).values(
                id=1, email=email, refresh_token=refresh_token_encrypted, scopes=scopes,
                status="ok", error=None, connected_at=_now(),
            ))

    def get_entra_cache(self) -> str | None:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.entra_cache.c.cache)).scalar()

    def save_entra_cache(self, encrypted: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.entra_cache))
            conn.execute(sa.insert(self.entra_cache).values(id=1, cache=encrypted, updated_at=_now()))

    def get_google_connection(self) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.google_connection)).first()
        return dict(row._mapping) if row else None

    def set_google_connection_status(self, status: str, error: str | None = None) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.google_connection).values(status=status, error=error))

    def touch_google_connection(self) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.google_connection).values(last_used_at=_now()))

    def delete_google_connection(self) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.google_connection))

    # -- uploads -----------------------------------------------------------

    def save_upload(self, source: str, filename: str, content: bytes, mode: str) -> int:
        """Keep the uploaded file itself, so every loaded version can be traced back."""
        with self.db.begin() as conn:
            result = conn.execute(
                sa.insert(self.uploads).values(
                    source=source,
                    filename=filename,
                    size_bytes=len(content),
                    sha256=hashlib.sha256(content).hexdigest(),
                    mode=mode,
                    uploaded_at=_now(),
                    content=content,
                )
            )
            return result.inserted_primary_key[0]

    def link_upload(self, upload_id: int, run_id: int) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.uploads).where(self.uploads.c.id == upload_id).values(run_id=run_id))

    def list_uploads(self, source: str | None = None, limit: int = 50) -> list[Upload]:
        cols = [c for c in self.uploads.c if c.name != "content"]
        query = sa.select(*cols).order_by(self.uploads.c.id.desc()).limit(limit)
        if source is not None:
            query = query.where(self.uploads.c.source == source)
        with self.db.connect() as conn:
            return [Upload(**r._mapping) for r in conn.execute(query).all()]

    def load_history(self, source: str) -> list[tuple[Upload, str | None]]:
        """Every stored upload for a source, oldest first, with its run's status."""
        cols = [c for c in self.uploads.c if c.name != "content"]
        query = (
            sa.select(*cols, self.runs.c.status)
            .select_from(self.uploads.outerjoin(self.runs, self.uploads.c.run_id == self.runs.c.id))
            .where(self.uploads.c.source == source)
            .order_by(self.uploads.c.id)
        )
        with self.db.connect() as conn:
            rows = conn.execute(query).all()
        out = []
        for r in rows:
            data = dict(r._mapping)
            status = data.pop("status")
            out.append((Upload(**data), status))
        return out

    def table_loads(self, source: str) -> dict[str, tuple[dt.datetime, int, str]]:
        """The latest successful load of each dataset of a source: key -> (finished, rows written, mode)."""
        latest = (sa.select(self.runs.c.dataset_key, sa.func.max(self.runs.c.id).label("id"))
                  .where(self.runs.c.source == source, self.runs.c.status == "succeeded")
                  .group_by(self.runs.c.dataset_key).subquery())
        query = sa.select(self.runs.c.dataset_key, self.runs.c.finished_at, self.runs.c.rows_written, self.runs.c.mode) \
            .join(latest, self.runs.c.id == latest.c.id)
        with self.db.connect() as conn:
            return {r.dataset_key: (r.finished_at, r.rows_written, r.mode) for r in conn.execute(query).all()}

    def drop_table(self, table: str) -> None:
        """Delete a table of loaded data (a database source's table that was unchosen), and its view."""
        holder = self.data_for(table)
        holder.drop_current_view(table)
        with holder.db.begin() as conn:
            conn.execute(sa.text(f"DROP TABLE IF EXISTS {holder.qualified(table)}"))
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.table_keys).where(self.table_keys.c.table_name == table))
            conn.execute(sa.delete(self.table_increments).where(self.table_increments.c.table_name == table))
            conn.execute(sa.delete(self.hidden_tables).where(self.hidden_tables.c.table_name == table))
            conn.execute(sa.delete(self.table_history).where(self.table_history.c.table_name == table))
            conn.execute(sa.delete(self.table_samples).where(self.table_samples.c.table_name == table))
            conn.execute(sa.delete(self.table_shapes).where(self.table_shapes.c.table_name == table))

    # -- key scans and natural keys ------------------------------------------

    def get_table_key(self, table: str) -> dict[str, Any] | None:
        """The latest key scan of a table and its chosen natural key, if either exists."""
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.table_keys).where(self.table_keys.c.table_name == table)).first()
        if row is None:
            return None
        return {"scan": row.scan, "scanned_at": row.scanned_at, "key": row.key_columns, "key_set_at": row.key_set_at}

    def _upsert_key_row(self, table: str, **values: Any) -> None:
        with self.db.begin() as conn:
            done = conn.execute(sa.update(self.table_keys).where(self.table_keys.c.table_name == table).values(**values))
            if not done.rowcount:
                conn.execute(sa.insert(self.table_keys).values(table_name=table, **values))

    def save_key_scan(self, table: str, scan: dict[str, Any]) -> None:
        self._upsert_key_row(table, scan=json.loads(json.dumps(scan, default=str)), scanned_at=_now())

    def save_table_key(self, table: str, columns: list[str] | None) -> None:
        """Set (or, with None, clear) the natural key of a table."""
        self._upsert_key_row(table, key_columns=columns, key_set_at=_now() if columns else None)

    # -- what a table's loads look like (drift.py) --------------------------------------

    def get_shape(self, table: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.table_shapes).where(self.table_shapes.c.table_name == table)).first()
        return dict(row._mapping) if row else None

    def save_shape(self, table: str, **values: Any) -> None:
        with self.db.begin() as conn:
            done = conn.execute(sa.update(self.table_shapes).where(self.table_shapes.c.table_name == table).values(**values))
            if not done.rowcount:
                conn.execute(sa.insert(self.table_shapes).values(table_name=table, **values))

    def table_warnings(self) -> dict[str, list[dict[str, str]]]:
        """What people should know about each table's loads, until they say they've seen it."""
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.table_shapes.c.table_name, self.table_shapes.c.warnings)).all()
        return {r.table_name: r.warnings for r in rows if r.warnings}

    # -- the change log (audit.py) ---------------------------------------------------

    def add_audit(self, who: str, action: str, was: str | None = None, sql: str | None = None) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.insert(self.audit_log).values(at=_now(), who=who[:320], action=action, was=was, sql=sql))

    def list_audit(self, text: str | None = None, since: dt.datetime | None = None, until: dt.datetime | None = None,
                   limit: int = 200) -> list[dict[str, Any]]:
        """Changes, newest first; `text` is part of who, what it was or what it became."""
        c = self.audit_log.c
        query = sa.select(self.audit_log).order_by(c.id.desc()).limit(limit)
        for word in (text or "").lower().split():
            like = "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            query = query.where(sa.or_(*(sa.func.lower(x).like(like, escape="\\") for x in (c.who, c.action, c.was))))
        if since is not None:
            query = query.where(c.at >= since)
        if until is not None:
            query = query.where(c.at <= until)
        with self.db.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(query)]

    # -- renaming a source ---------------------------------------------------------

    def rename_source(self, old: str, new: str) -> None:
        self._routes = None
        """Rename a source in eyetable's records: its config, catalog, runs, files, tags and groups.
        (Its tables are Engine.rename's job.)"""
        if self.source_exists(new):
            raise ValueError(f"there is already a source named {new}")
        with self.db.begin() as conn:
            for table in (self.sources, ):
                conn.execute(sa.update(table).where(table.c.name == old).values(name=new))
            for table in (self.datasets, self.runs, self.uploads, self.source_tags):
                conn.execute(sa.update(table).where(table.c.source == old).values(source=new))
            for row in conn.execute(sa.select(self.groups.c.id, self.groups.c.members)).all():
                if old in row.members:
                    conn.execute(sa.update(self.groups).where(self.groups.c.id == row.id)
                                 .values(members=[new if m == old else m for m in row.members]))

    # -- history tables -------------------------------------------------------------

    def keyed_tables(self) -> set[str]:
        """The tables with a natural key."""
        with self.db.connect() as conn:  # a cleared key is JSON null, so it's checked here, not in SQL
            rows = conn.execute(sa.select(self.table_keys.c.table_name, self.table_keys.c.key_columns)).all()
        return {r.table_name for r in rows if r.key_columns}

    def histories(self) -> set[str]:
        """The tables that keep history."""
        with self.db.connect() as conn:
            return set(conn.execute(sa.select(self.table_history.c.table_name)).scalars())

    def has_history(self, table: str) -> bool:
        return table in self.histories()

    def set_history(self, table: str, on: bool) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.table_history).where(self.table_history.c.table_name == table))
            if on:
                conn.execute(sa.insert(self.table_history).values(table_name=table, set_at=_now()))

    def history_key(self, table: str) -> list[str] | None:
        """The natural key a history table merges by; None if the table doesn't keep history."""
        if not self.has_history(table):
            return None
        saved = self.get_table_key(table)
        return saved["key"] if saved and saved.get("key") else None

    def take_merge_stats(self) -> dict[str, int] | None:
        """The counts of the last history merge on this thread (once)."""
        stats = getattr(self._merges, "stats", None)
        self._merges.stats = None
        return stats

    def take_load_warnings(self) -> list[str]:
        """Warnings from the last load on this thread (once): columns kept empty, views not updated."""
        warnings = getattr(self._merges, "warnings", None) or []
        self._merges.warnings = []
        return warnings

    def _warn(self, text: str) -> None:
        from eyetable import loadlog

        loadlog.step("Warning: " + text)
        if not getattr(self._merges, "warnings", None):
            self._merges.warnings = []
        self._merges.warnings.append(text)

    def _warn_missing(self, table: str, missing: list[str], deps: list[str]) -> None:
        """Columns the table has but this load doesn't: kept, and NULL in the rows it writes. Whoever ran the
        load tells people, the first time (drift.py)."""
        from eyetable import loadlog

        self._merges.views = deps
        if missing:
            loadlog.step(f"{', '.join(missing)} not in this load: kept in {table}, NULL in its rows")

    def take_load_facts(self) -> dict[str, Any]:
        """What the last load on this thread wrote (once): its columns' kinds, and, when the table keeps
        columns the load doesn't have, the views on it (None: such columns went)."""
        facts = {"kinds": getattr(self._merges, "kinds", None) or {}, "views": getattr(self._merges, "views", None),
                 "not_deleted": bool(getattr(self._merges, "not_deleted", False))}
        self._merges.kinds = self._merges.views = self._merges.not_deleted = None
        return facts

    def _held_by_type(self, exc: Exception, table: str, tgt: dict[str, Any], src: dict[str, Any], deps: list[str]) -> None:
        """Raise Held if `exc` is a value that doesn't fit its column's type, which can't be changed here."""
        if not isinstance(exc, sa.exc.DBAPIError) or not isinstance(exc, (sa.exc.DataError, sa.exc.ProgrammingError, sa.exc.NotSupportedError)):
            return
        wider = [c for c in src if c in tgt and merge_kinds(kind_of(tgt[c]), kind_of(src[c])) not in (kind_of(tgt[c]), None)]
        if not wider:
            return
        cols = ", ".join(f"{c} ({kind_of(tgt[c])} in the table, {kind_of(src[c])} now)" for c in wider)
        raise Held(f"Values in {cols} no longer fit {table}, so nothing was loaded and the table was left as it was.",
                   "Fix the odd values at the source and load again" + (
                       f", or drop the views built on it ({', '.join(deps)}), load, and make them again: the column's type can "
                       "change once nothing depends on it." if deps else ".")) from exc

    @_routed
    def dependent_views(self, table: str) -> list[str]:
        """Views built on the table or on its <table>_current view (other than that view itself), e.g. a
        view saved from the query window, including views that only use its row type (such as
        as_of(NULL::<table>, ...)). While there are any, loads keep the table's columns and its _current
        view (see write). Postgres only; [] elsewhere."""
        if self.db.dialect.name != "postgresql" or self.is_work_table(table):
            return []
        refs = [self.qualified(table), self.qualified(self.current_view(table))]
        with self.db.connect() as conn:
            oids = [o for o in (conn.execute(sa.text("SELECT to_regclass(:r)::oid"), {"r": r}).scalar() for r in refs) if o]
            if not oids:
                return []
            # a view can depend on the relation itself, or only on its row type (pg_type)
            types = conn.execute(sa.text("SELECT reltype FROM pg_class WHERE oid = ANY(:oids)"), {"oids": oids}).scalars().all()
            rows = conn.execute(sa.text(
                "SELECT DISTINCT dn.nspname || '.' || dc.relname FROM pg_depend d "
                "JOIN pg_rewrite rw ON rw.oid = d.objid JOIN pg_class dc ON dc.oid = rw.ev_class "
                "JOIN pg_namespace dn ON dn.oid = dc.relnamespace "
                "WHERE d.classid = 'pg_rewrite'::regclass AND d.refobjid = ANY(:refs) AND dc.oid <> ALL(:oids) ORDER BY 1"),
                {"refs": [*oids, *types], "oids": oids}).scalars().all()
        return list(rows)

    @_routed
    def current_rows(self, ref: str) -> str:
        """A table as SQL to select from: a history table's current versions only, else the table."""
        if self.has_history(ref) and ACTIVE_COLUMN in {c["name"] for c in self.columns(ref)}:
            prep = self.db.dialect.identifier_preparer
            return f"(SELECT * FROM {self.qualified(ref)} WHERE {prep.quote(ACTIVE_COLUMN)} = 1) current_rows"
        return self.qualified(ref)

    def _merge(self, table: str, batches: Iterable[list[dict[str, Any]]], run_id: int, origin: Any,
               key: list[str], full: bool = False) -> int:
        """Load batches into a history table by its natural key `key`: a key not there yet is added
        (ET_isCurrent 1, ET_fromdate now, ET_todate 9999-12-31); a key whose other columns changed gets a
        new version the same way and its current version is closed (ET_isCurrent 0, ET_todate now); an
        unchanged row is left as it is. Nothing is ever deleted: with `full` (the batches are the whole
        source), a current row whose key didn't come in is closed and gets ET_TOMBSTONE 1. A key that comes
        in again, in any load, gets a new current version, and its flag goes back to 0. Returns the rows read."""
        from eyetable import loadlog

        schema, name = self.split(table)
        incoming = self.ref(schema, f"{name[:50]}__incoming")
        loadlog.step(f"{table} keeps history: reading the load into {incoming}, then merging it by {' + '.join(key)}")
        rows = self.write(incoming, batches, "replace", run_id, origin=origin)
        try:
            if not rows and self.table_exists(table):  # nothing came, not even columns to merge by
                if full:
                    raise Held(f"The source gave no rows at all, so {table} was left as it was and nothing was marked as deleted.",
                               "Check that the source is right and that its login can still see the rows, then load again.")
                return 0
            if full and drift.far_fewer(rows, ((self.get_shape(table) or {}).get("normal") or {}).get("rows")):
                loadlog.step(f"{rows:,} rows is far fewer than usual, so the rows that didn't come aren't marked as deleted")
                self._merges.not_deleted, full = True, False
            stats = self._merge_into(table, incoming, key, rows, full)
        except sa.exc.DBAPIError as exc:
            self._held_by_type(exc, table, {c["name"]: c["type"] for c in self.columns(table)},
                               {c["name"]: c["type"] for c in self.columns(incoming)}, self.dependent_views(table))
            raise
        finally:
            with self.db.begin() as conn:
                conn.execute(sa.text(f"DROP TABLE IF EXISTS {self.qualified(incoming)}"))
        self._merges.stats = stats
        loadlog.step(f"History merge into {table}: {stats['new']:,} new, {stats['changed']:,} changed "
                     f"(their old versions closed), {stats['unchanged']:,} unchanged"
                     + (f", {stats['deleted']:,} no longer in the source ({TOMBSTONE_COLUMN} set to 1)" if stats["deleted"] else "")
                     + (f", {stats['returned']:,} back in the source ({TOMBSTONE_COLUMN} set to 0)" if stats["returned"] else ""))
        return rows

    def _merge_into(self, table: str, incoming: str, key: list[str], rows: int,
                    full: bool = False) -> dict[str, int]:
        db = self.db
        prep = db.dialect.identifier_preparer
        q = prep.quote
        clock = dt.datetime.now()  # the server's local time, kept to the millisecond
        now = clock.replace(microsecond=clock.microsecond // 1000 * 1000)
        if full and not rows and self.table_exists(table):  # more likely a source gone wrong than every row deleted
            raise ValueError(f"this full load has no rows, which would mark every row of {table} as deleted. Nothing was changed.")
        inc_cols = {c["name"]: c["type"] for c in self.columns(incoming)}
        missing = [k for k in key if k not in inc_cols]
        if missing:
            raise Held(f"This load has no column {', '.join(missing)}, which {table} is matched up by (its natural key), so "
                       "nothing was loaded and the table was left as it was.",
                       "If the column was only left out by mistake, put it back at the source and load again. If it's gone for "
                       "good or has a new name, clear the natural key in Preview Data, load, and choose the new one; clearing it "
                       "starts the table's history over, so export the old versions first if you need them.")
        qi = self.qualified(incoming)
        keys_sql = ", ".join(q(k) for k in key)
        with db.connect() as conn:
            nulls = conn.execute(sa.text(f"SELECT COUNT(*) FROM {qi} WHERE " +
                                         " OR ".join(f"{q(k)} IS NULL" for k in key))).scalar_one()
            dups = conn.execute(sa.text(f"SELECT COUNT(*) FROM (SELECT {keys_sql} FROM {qi} GROUP BY {keys_sql} "
                                        f"HAVING COUNT(*) > 1) d")).scalar_one()
        if nulls or dups:
            raise ValueError(f"a history table needs one row per {' + '.join(key)} in each load; this one has "
                             + " and ".join(x for x in [f"{nulls:,} row{'s' if nulls != 1 else ''} with no value in it" if nulls else "",
                                                        f"{dups:,} value{'s' if dups != 1 else ''} more than once" if dups else ""] if x)
                             + ". Nothing was changed.")
        schema, name = self.split(table)
        meta = {ID_COLUMN, *META_COLUMNS, *HISTORY_COLUMNS}
        if not self.table_exists(table):  # the first load: every row is a first, current version
            with db.begin() as conn:
                self._rename(conn, incoming, name)
                self._add_history_columns(conn, table, now)
            return {"new": rows, "changed": 0, "unchanged": 0, "deleted": 0, "returned": 0}
        tgt_cols = {c["name"]: c["type"] for c in self.columns(table)}
        with db.begin() as conn:
            if ACTIVE_COLUMN not in tgt_cols:  # history just turned on: today's rows are the first versions
                self._add_history_columns(conn, table, now)
            if TOMBSTONE_COLUMN not in tgt_cols:  # made before there were tombstones
                self._add_tombstone(conn, table)
            for c, typ in inc_cols.items():  # a column first seen in this load
                if c not in tgt_cols and c not in meta:
                    self._add_column(conn, self.qualified(table), c, typ.compile(dialect=db.dialect))
                    tgt_cols[c] = typ
            deps = self.dependent_views(table)
            if not deps and db.dialect.name != "sqlite":  # a column whose new values need a wider type gets it
                for c, typ in inc_cols.items():
                    if c in meta or c in key or c not in tgt_cols:
                        continue
                    widened = merge_kinds(kind_of(tgt_cols[c]), kind_of(typ))
                    if widened != kind_of(tgt_cols[c]) and widened is not None:
                        self._alter_type(conn, self.qualified(table), c, sa_type(widened).compile(dialect=db.dialect))
                        tgt_cols[c] = sa_type(widened)
            data = [c for c in tgt_cols if c not in meta]
            self._warn_missing(table, [c for c in data if c not in inc_cols and c not in key], deps)
            t, i = q(name), "i"
            text = self._text_sql

            # SQL Server compares text without regard to case by default; a binary collation makes
            # "bolt" and "BOLT" differ, as they do in Postgres
            exact = " COLLATE Latin1_General_BIN2" if self.mssql else ""

            def as_text(side: str, col: str) -> str:
                return f"CAST({side}.{q(col)} AS {text}){exact}"

            same_key = " AND ".join(f"{as_text(i, k)} = {as_text('{T}', k)}" for k in key)
            changed = " OR ".join(
                self._distinct(as_text(i, c) if c in inc_cols else f"CAST(NULL AS {text}){exact}", as_text("{T}", c))
                for c in data if c not in key) or "1 = 0"
            tomb, came_in = q(TOMBSTONE_COLUMN), f"EXISTS (SELECT 1 FROM {qi} {i} WHERE {same_key.replace('{T}', t)})"
            returned = conn.execute(sa.text(
                f"UPDATE {self.qualified(table)} SET {tomb} = 0 WHERE {tomb} = 1 AND {came_in}")).rowcount or 0
            deleted = conn.execute(sa.text(
                f"UPDATE {self.qualified(table)} SET {tomb} = 1, {q(ACTIVE_COLUMN)} = 0, {q(TO_COLUMN)} = :now "
                f"WHERE {q(ACTIVE_COLUMN)} = 1 AND NOT {came_in}"), {"now": now}).rowcount or 0 if full else 0
            closed = conn.execute(sa.text(
                f"UPDATE {self.qualified(table)} SET {q(ACTIVE_COLUMN)} = 0, {q(TO_COLUMN)} = :now "
                f"WHERE {q(ACTIVE_COLUMN)} = 1 AND EXISTS (SELECT 1 FROM {qi} {i} WHERE "
                f"{same_key.replace('{T}', t)} AND ({changed.replace('{T}', t)}))"), {"now": now}).rowcount or 0

            def value(c: str) -> str:
                if c not in inc_cols:
                    return "NULL"
                if type(inc_cols[c]) is type(tgt_cols[c]) or db.dialect.name == "sqlite":
                    return f"{i}.{q(c)}"
                return f"CAST({i}.{q(c)} AS {tgt_cols[c].compile(dialect=db.dialect)})"

            cols = data + [TIMESTAMP_COLUMN, SOURCE_COLUMN, RUN_ID_COLUMN, TOMBSTONE_COLUMN,
                           ACTIVE_COLUMN, FROM_COLUMN, TO_COLUMN]
            select = [value(c) for c in data] + [f"{i}.{q(TIMESTAMP_COLUMN)}", f"{i}.{q(SOURCE_COLUMN)}",
                                                 f"{i}.{q(RUN_ID_COLUMN)}", "0", "1", ":now", ":forever"]
            inserted = conn.execute(sa.text(
                f"INSERT INTO {self.qualified(table)} ({', '.join(q(c) for c in cols)}) "
                f"SELECT {', '.join(select)} FROM {qi} {i} WHERE NOT EXISTS (SELECT 1 FROM {self.qualified(table)} h "
                f"WHERE h.{q(ACTIVE_COLUMN)} = 1 AND {same_key.replace('{T}', 'h')})"),
                {"now": now, "forever": FOREVER}).rowcount or 0
        return {"new": inserted - closed - returned, "changed": closed, "unchanged": rows - inserted, "deleted": deleted,
                "returned": returned}

    def _add_tombstone(self, conn: sa.Connection, table: str) -> None:
        """Give a table made before ET_TOMBSTONE the column, 0 in every row it has."""
        self._add_column(conn, self.qualified(table), TOMBSTONE_COLUMN,
                         f"{sa_type(META_COLUMNS[TOMBSTONE_COLUMN]).compile(dialect=self.db.dialect)} NOT NULL DEFAULT 0")

    def _add_history_columns(self, conn: sa.Connection, table: str, now: dt.datetime) -> None:
        q = self.db.dialect.identifier_preparer.quote
        stamp = sa_type("timestamp").compile(dialect=self.db.dialect)
        for col, ddl in ((ACTIVE_COLUMN, "INTEGER"), (FROM_COLUMN, stamp), (TO_COLUMN, stamp)):
            self._add_column(conn, self.qualified(table), col, ddl)
        conn.execute(sa.text(f"UPDATE {self.qualified(table)} SET {q(ACTIVE_COLUMN)} = 1, {q(FROM_COLUMN)} = :now, "
                             f"{q(TO_COLUMN)} = :forever"), {"now": now, "forever": FOREVER})

    # -- hidden tables -----------------------------------------------------------

    def hidden(self) -> set[str]:
        """The tables hidden in Sources, which loads skip."""
        with self.db.connect() as conn:
            return set(conn.execute(sa.select(self.hidden_tables.c.table_name)).scalars())

    def set_hidden(self, table: str, hidden: bool) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.hidden_tables).where(self.hidden_tables.c.table_name == table))
            if hidden:
                conn.execute(sa.insert(self.hidden_tables).values(table_name=table, hidden_at=_now()))

    # -- incremental loads ----------------------------------------------------

    def get_increment(self, table: str) -> str | None:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.table_increments.c.column_name)
                                .where(self.table_increments.c.table_name == table)).scalar()

    def increments(self) -> dict[str, str]:
        """Every table's incremental column: table -> column."""
        with self.db.connect() as conn:
            return {r.table_name: r.column_name for r in conn.execute(sa.select(self.table_increments))}

    def save_increment(self, table: str, column: str | None) -> None:
        """Set (or, with None, clear) the column a table's incremental loads go by."""
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.table_increments).where(self.table_increments.c.table_name == table))
            if column:
                conn.execute(sa.insert(self.table_increments).values(table_name=table, column_name=column, set_at=_now()))

    @_routed
    def max_value(self, table: str, column: str, type_: sa.types.TypeEngine | None = None) -> Any:
        """The largest value of a column, read as its own type (a datetime for a time column)."""
        if type_ is not None and isinstance(type_, sa.DateTime):
            type_ = UTCDateTime() if type_.timezone else sa.DateTime()
        col = sa.column(column, type_ if type_ is not None else sa.Text())
        schema, name = self.split(table)
        query = sa.select(sa.func.max(col)).select_from(sa.table(name, schema=schema))
        with self.db.connect() as conn:
            return conn.execute(query).scalar()

    @_routed
    def replace_older(self, table: str, key: list[str], run_id: int) -> int:
        """After an incremental load, delete each row that a row of run `run_id` with the same key replaces."""
        prep = self.db.dialect.identifier_preparer
        q, idc, run = self.qualified(table), prep.quote(ID_COLUMN), prep.quote(RUN_ID_COLUMN)
        same = " AND ".join(f"n.{prep.quote(c)} = o.{prep.quote(c)}" for c in key)
        with self.db.begin() as conn:
            done = conn.execute(sa.text(
                f"DELETE FROM {q} WHERE {idc} IN (SELECT o.{idc} FROM {q} o JOIN {q} n "
                f"ON n.{run} = :run AND n.{idc} > o.{idc} AND {same})"), {"run": run_id})
        return done.rowcount or 0

    @_routed
    def replace_statements(self, table: str, batches: Iterable[list[dict[str, Any]]], run_id: int, origin: Any,
                           labels: Callable[[], list[str]]) -> tuple[int, int]:
        """An incremental load of a statement set: read the rows into <table>__incoming, then in one
        transaction delete the table's rows of the statements that ran (ET_statement in `labels()`,
        asked once every row is in) and add the new ones. If anything fails, the table is as it
        was. Returns (rows added, rows deleted)."""
        from eyetable import loadlog

        schema, name = self.split(table)
        incoming = self.ref(schema, f"{name[:50]}__incoming")
        loadlog.step(f"Reading the statements into {incoming}; their old rows in {table} are replaced once every row is in")
        rows = self.write(incoming, batches, "replace", run_id, origin=origin)
        if not self.dependent_views(table):
            self.drop_current_view(table)  # the swap may widen columns, which a view would block
        try:
            ran = labels()
            deleted = self._swap_statements(table, incoming, ran)
        except sa.exc.DBAPIError as exc:
            self._held_by_type(exc, table, {c["name"]: c["type"] for c in self.columns(table)},
                               {c["name"]: c["type"] for c in self.columns(incoming)}, self.dependent_views(table))
            raise
        finally:
            with self.db.begin() as conn:
                conn.execute(sa.text(f"DROP TABLE IF EXISTS {self.qualified(incoming)}"))
            self.refresh_current_view(table)
        loadlog.step(f"Replaced {len(ran):,} statement{'s' if len(ran) != 1 else ''} in {table}: "
                     f"{deleted:,} old rows deleted, {rows:,} new rows added")
        return rows, deleted

    def _swap_statements(self, table: str, incoming: str, labels: list[str]) -> int:
        db = self.db
        q = db.dialect.identifier_preparer.quote
        inc_cols = {c["name"]: c["type"] for c in self.columns(incoming)}
        tgt_cols = {c["name"]: c["type"] for c in self.columns(table)}
        if STATEMENT_COLUMN not in tgt_cols:
            raise ValueError(f"{table} has no {STATEMENT_COLUMN} column to tell its statements apart; run a full load")
        meta = {ID_COLUMN, *META_COLUMNS}
        qt, qi = self.qualified(table), self.qualified(incoming)
        deps = self.dependent_views(table)
        self._warn_missing(table, [c for c in tgt_cols if c not in meta and c not in inc_cols], deps)
        with db.begin() as conn:
            if TOMBSTONE_COLUMN not in tgt_cols:  # made before there were tombstones
                self._add_tombstone(conn, table)
                tgt_cols[TOMBSTONE_COLUMN] = inc_cols[TOMBSTONE_COLUMN]
            for c, typ in inc_cols.items():
                if c in meta:
                    continue
                if c not in tgt_cols:  # a column first seen in this load
                    self._add_column(conn, qt, c, typ.compile(dialect=db.dialect))
                    tgt_cols[c] = typ
                    continue
                current, new = kind_of(tgt_cols[c]), kind_of(typ)
                widened = merge_kinds(current, new)
                # views on the table block changing a column's type: the values are cast to it instead
                if widened != current and db.dialect.name != "sqlite" and not deps:  # e.g. whole numbers that now have decimals
                    self._alter_type(conn, qt, c, sa_type(widened).compile(dialect=db.dialect))
                    tgt_cols[c] = sa_type(widened)
            deleted = 0
            if labels:
                deleted = conn.execute(
                    sa.text(f"DELETE FROM {qt} WHERE {q(STATEMENT_COLUMN)} IN :labels")
                    .bindparams(sa.bindparam("labels", expanding=True)), {"labels": list(labels)}).rowcount or 0
            cols = [c for c in inc_cols if c != ID_COLUMN]

            def value(c: str) -> str:
                if type(inc_cols[c]) is type(tgt_cols[c]) or db.dialect.name == "sqlite":
                    return q(c)
                return f"CAST({q(c)} AS {tgt_cols[c].compile(dialect=db.dialect)})"

            conn.execute(sa.text(f"INSERT INTO {qt} ({', '.join(q(c) for c in cols)}) "
                                 f"SELECT {', '.join(value(c) for c in cols)} FROM {qi} ORDER BY {q(ID_COLUMN)}"))
        return deleted

    @_routed
    def delete_run_rows(self, table: str, run_id: int) -> None:
        """Take out the rows a failed incremental load had already added."""
        if not self.table_exists(table):
            return
        prep = self.db.dialect.identifier_preparer
        with self.db.begin() as conn:
            conn.execute(sa.text(f"DELETE FROM {self.qualified(table)} WHERE {prep.quote(RUN_ID_COLUMN)} = :run"),
                         {"run": run_id})

    def last_loaded(self, source: str) -> dt.datetime | None:
        """When data last finished loading into this source successfully."""
        query = sa.select(sa.func.max(self.runs.c.finished_at)).where(
            self.runs.c.source == source, self.runs.c.status == "succeeded"
        )
        with self.db.connect() as conn:
            return conn.execute(query).scalar()

    def upload_content(self, upload_id: int) -> bytes:
        with self.db.connect() as conn:
            content = conn.execute(
                sa.select(self.uploads.c.content).where(self.uploads.c.id == upload_id)
            ).scalar()
        if content is None:
            raise LookupError(f"no upload {upload_id}")
        return content

    # -- data --------------------------------------------------------------

    # A table is named by a "ref": "name" for a table in the data schema, or "schema.name" for a
    # table a source was given a name of its own for, in a schema of its own.

    def split(self, ref: str) -> tuple[str | None, str]:
        """(schema, table name) of a table ref."""
        if "." in ref:
            schema, name = ref.split(".", 1)
            return schema, name
        return self.data_schema, ref

    def ref(self, schema: str | None, name: str) -> str:
        """The ref of a table: plain in the data schema, schema.name anywhere else."""
        return name if schema in (None, self.data_schema) else f"{schema}.{name}"

    def ensure_schema(self, schema: str | None) -> None:
        """Create a schema if it isn't there yet, and tell whoever asked (the query window shares it)."""
        if not schema or schema in self._schemas_made or self.db.dialect.name == "sqlite":
            return
        with self.db.begin() as conn:
            if self.mssql:
                quoted = self.db.dialect.identifier_preparer.quote_schema(schema).replace("'", "''")
                conn.execute(sa.text(f"IF SCHEMA_ID(:s) IS NULL EXEC('CREATE SCHEMA {quoted}')"), {"s": schema})
            else:
                conn.execute(CreateSchema(schema, if_not_exists=True))
        self._schemas_made.add(schema)
        for hook in self.schema_hooks:
            try:
                hook(schema)
            except Exception:
                pass  # sharing with the query window is a nicety; a load must not fail on it

    def other_schemas(self) -> list[str]:
        """Schemas besides the data schema that hold source tables: ones sources were given, and
        the archives (<schema>_archived) of those and of the data schema. Only those that exist."""
        if self.db.dialect.name == "sqlite":
            return []
        from eyetable import targets

        wanted = {f"{self.data_schema}_archived"}
        for src in self.list_sources():
            try:
                refs = targets.tables(src)
            except Exception:
                continue
            for ref in refs:
                schema = self.split(ref)[0]
                if schema and schema != self.data_schema:
                    wanted |= {schema, f"{schema}_archived"}
        existing = set(sa.inspect(self.db).get_schema_names())
        return sorted(wanted & existing)

    @_routed
    def columns(self, ref: str) -> list[dict[str, Any]]:
        schema, name = self.split(ref)
        return sa.inspect(self.db).get_columns(name, schema=schema)

    @_routed
    def table_exists(self, table: str) -> bool:
        schema, name = self.split(table)
        return sa.inspect(self.db).has_table(name, schema=schema)

    @_routed
    def archive_table(self, ref: str, when: dt.datetime | None = None) -> str | None:
        """Keep a table out of the way under a dated name: eyetable_raw.ledger becomes
        eyetable_raw_archived.ledger_20261113_161034. Returns its new ref (None if there was no table)."""
        if not self.table_exists(ref):
            return None
        self.drop_current_view(ref)  # the archived copy has no view; the next load makes one for the new table
        schema, name = self.split(ref)
        stamp = (when or dt.datetime.now()).strftime("%Y%m%d_%H%M%S")
        new_name = f"{name[:63 - len(stamp) - 1]}_{stamp}"
        prep = self.db.dialect.identifier_preparer
        if self.db.dialect.name == "sqlite" or not schema:  # no schemas: a dated name beside it
            with self.db.begin() as conn:
                self._rename(conn, ref, new_name)
            return new_name
        archive = f"{schema}_archived"[:63]
        self.ensure_schema(archive)
        with self.db.begin() as conn:
            self._rename(conn, ref, new_name)
            moved = f"{prep.quote_schema(schema)}.{prep.quote(new_name)}"
            if self.mssql:
                conn.execute(sa.text(f"ALTER SCHEMA {prep.quote_schema(archive)} TRANSFER {moved}"))
            else:
                conn.execute(sa.text(f"ALTER TABLE {moved} SET SCHEMA {prep.quote_schema(archive)}"))
        return f"{archive}.{new_name}"

    # -- SQL that differs between databases --------------------------------------------

    @property
    def mssql(self) -> bool:
        return self.db.dialect.name == "mssql"

    def _add_column(self, conn: sa.Connection, qualified: str, col: str, ddl: str) -> None:
        q = self.db.dialect.identifier_preparer.quote
        conn.execute(sa.text(f"ALTER TABLE {qualified} {'ADD' if self.mssql else 'ADD COLUMN'} {q(col)} {ddl}"))

    def _alter_type(self, conn: sa.Connection, qualified: str, col: str, ddl: str) -> None:
        q = self.db.dialect.identifier_preparer.quote(col)
        if self.mssql:
            conn.execute(sa.text(f"ALTER TABLE {qualified} ALTER COLUMN {q} {ddl}"))
        else:
            conn.execute(sa.text(f"ALTER TABLE {qualified} ALTER COLUMN {q} TYPE {ddl} USING {q}::{ddl}"))

    def _rename(self, conn: sa.Connection, ref: str, new_name: str) -> None:
        """Rename a table in its schema."""
        if self.mssql:
            schema, name = self.split(ref)
            conn.execute(sa.text("EXEC sp_rename :old, :new"), {"old": f"{schema}.{name}" if schema else name, "new": new_name})
        else:
            conn.execute(sa.text(f"ALTER TABLE {self.qualified(ref)} RENAME TO "
                                 f"{self.db.dialect.identifier_preparer.quote(new_name)}"))

    @property
    def _text_sql(self) -> str:
        return "NVARCHAR(MAX)" if self.mssql else "TEXT"

    def _distinct(self, a: str, b: str) -> str:
        """SQL that's true when a and b differ, NULL counting as a value."""
        if self.db.dialect.name == "postgresql":
            return f"{a} IS DISTINCT FROM {b}"
        if self.db.dialect.name == "sqlite":
            return f"{a} IS NOT {b}"
        return f"({a} <> {b} OR ({a} IS NULL AND {b} IS NOT NULL) OR ({a} IS NOT NULL AND {b} IS NULL))"

    # -- routing: tables whose source loads into another destination (destinations.py) --

    def _route_map(self) -> dict[str, str]:
        if self._routes is None:
            from eyetable import targets

            routes: dict[str, str] = {}
            for src in self.list_sources():
                dest = (src.config or {}).get("destination")
                if dest and dest != "eyetable":
                    try:
                        for ref in targets.tables(src):
                            routes[ref] = dest
                    except Exception:
                        continue
            self._routes = routes
        return self._routes

    @staticmethod
    def _base_table(table: str) -> str:
        """The table a work table or view belongs to: parts__data__incoming__stg -> parts__data."""
        for suffix in ("__stg", "__incoming", "__stg", CURRENT_VIEW_SUFFIX):
            if table.endswith(suffix):
                table = table[: -len(suffix)]
        return table

    def route_of(self, table: str) -> str | None:
        """The destination a table loads into, when it isn't eyetable's own database."""
        routes = self._route_map()
        return routes.get(table) or routes.get(self._base_table(table))

    def data_for(self, table: str) -> "CoreStore":
        """The store that holds a table's data: this one, or one for the destination its source loads into."""
        dest = self.route_of(table)
        return self.destination_store(dest) if dest else self

    def destination_store(self, dest_id: str) -> "CoreStore":
        row = self.get_destination(dest_id)
        if row is None:
            raise ValueError(f"the destination {dest_id} no longer exists; route the source to another one")
        cached = self._dest_stores.get(dest_id)
        if cached and cached[0] == row.updated_at:
            return cached[1]
        from eyetable import dbconnect
        from eyetable import saved

        engine, _ = dbconnect.make_engine(saved.open_config(self, row.config, self.secret_key), fast=True, network=self.network)
        store = DataStore(self, engine, row.schema_name, dest_id)
        self._dest_stores[dest_id] = (row.updated_at, store)
        return store

    # -- <table>_current views -----------------------------------------------------

    @staticmethod
    def is_work_table(table: str) -> bool:
        """eyetable's in-between tables (staging, incoming rows), which get no view."""
        name = table.rsplit(".", 1)[-1]
        return name.endswith(("__stg", "__incoming")) or name.startswith(("et_reorder_", CUBE_PREFIX))

    def as_of_function(self, table: str) -> str:
        """On SQL Server, the ref of a history table's as-of function: dbo.parts__data_as_of. Postgres has
        one as_of for every table (authoring.py); a SQL Server function's columns are fixed, so each
        table gets its own: SELECT * FROM dbo.parts__data_as_of('2026-11-14')."""
        schema, name = self.split(table)
        return self.ref(schema, name[:128 - len(AS_OF_SUFFIX)] + AS_OF_SUFFIX)

    def current_view(self, table: str) -> str:
        """The ref of a table's view of its current rows: eyetable_raw.parts__data_current."""
        schema, name = self.split(table)
        view = name + CURRENT_VIEW_SUFFIX
        if len(view) > 63:  # Postgres names are at most 63 characters
            view = name[:63 - len(CURRENT_VIEW_SUFFIX)] + CURRENT_VIEW_SUFFIX
        return self.ref(schema, view)

    @_routed
    def drop_current_view(self, table: str) -> None:
        if self.is_work_table(table):
            return
        with self.db.begin() as conn:
            conn.execute(sa.text(f"DROP VIEW IF EXISTS {self.qualified(self.current_view(table))}"))
            if self.mssql:
                conn.execute(sa.text(f"DROP FUNCTION IF EXISTS {self.qualified(self.as_of_function(table))}"))

    @_routed
    def refresh_current_view(self, table: str) -> str | None:
        """(Re)make <table>_current: SELECT * FROM the table, WHERE "ET_isCurrent" = 1 for a history
        table. Returns the view's ref; None if there's no table, or a real table already has that name."""
        if self.is_work_table(table) or not self.table_exists(table):
            return None
        view = self.current_view(table)
        vschema, vname = self.split(view)
        if vname in sa.inspect(self.db).get_table_names(schema=vschema):
            return None
        q = self.db.dialect.identifier_preparer.quote
        history = ACTIVE_COLUMN in {c["name"] for c in self.columns(table)}
        where = f" WHERE {q(ACTIVE_COLUMN)} = 1" if history else ""
        select = f"SELECT * FROM {self.qualified(table)}{where}"
        if self.mssql:
            fn = self.qualified(self.as_of_function(table))
            q = self.db.dialect.identifier_preparer.quote
            with self.db.begin() as conn:
                conn.execute(sa.text(f"CREATE OR ALTER VIEW {self.qualified(view)} AS {select}"))
                if history:  # <table>_as_of(@at): the rows current at that time, remade with the table's columns
                    conn.execute(sa.text(
                        f"CREATE OR ALTER FUNCTION {fn}(@at datetime2) RETURNS TABLE AS RETURN "
                        f"SELECT * FROM {self.qualified(table)} WHERE {q(FROM_COLUMN)} <= @at AND {q(TO_COLUMN)} > @at"))
                else:
                    conn.execute(sa.text(f"DROP FUNCTION IF EXISTS {fn}"))
            return view
        if self.db.dialect.name == "postgresql" and vname in sa.inspect(self.db).get_view_names(schema=vschema):
            try:  # keeps views built on it: only adds the table's new columns at its end
                with self.db.begin() as conn:
                    conn.execute(sa.text(f"CREATE OR REPLACE VIEW {self.qualified(view)} AS {select}"))
                return view
            except Exception as exc:
                if self.dependent_views(table):
                    self._warn(f"{view} couldn't be updated ({str(exc).splitlines()[0]}); it shows {table} as it was "
                               "before this load's column changes")
                    return view
        with self.db.begin() as conn:
            conn.execute(sa.text(f"DROP VIEW IF EXISTS {self.qualified(view)}"))
            conn.execute(sa.text(f"CREATE VIEW {self.qualified(view)} AS {select}"))
        return view

    def data_tables(self) -> list[str]:
        """Every table of loaded data: in the data schema and the other schemas sources load into."""
        insp = sa.inspect(self.db)
        mine = {t.name for t in self.metadata.tables.values()} if self.meta_schema == self.data_schema else set()
        out = []
        for schema in [self.data_schema, *(s for s in self.other_schemas() if not s.endswith("_archived"))]:
            for name in sorted(insp.get_table_names(schema=schema)):
                if name not in mine and not self.is_work_table(name):
                    out.append(self.ref(schema, name))
        return out

    def refresh_current_views(self) -> list[str]:
        """Make (or remake) every data table's <table>_current view; returns the views."""
        return [v for v in (self.refresh_current_view(t) for t in self.data_tables()) if v]

    # -- samples: the first rows of a table, before its first full load ---------------

    def samples(self) -> set[str]:
        with self.db.connect() as conn:
            return set(conn.execute(sa.select(self.table_samples.c.table_name)).scalars())

    def sampled(self, table: str) -> bool:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.table_samples.c.rows).where(
                self.table_samples.c.table_name == table)).first() is not None

    def set_sampled(self, table: str, rows: int | None) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.table_samples).where(self.table_samples.c.table_name == table))
            if rows is not None:
                conn.execute(sa.insert(self.table_samples).values(table_name=table, rows=rows, sampled_at=_now()))

    def move_table_settings(self, old: str, new: str) -> None:
        """A table's natural key and scan, incremental column and hidden flag follow it to a new name."""
        with self.db.begin() as conn:
            for table in (self.table_keys, self.table_increments, self.hidden_tables, self.table_history, self.table_samples,
                          self.table_shapes):
                conn.execute(sa.delete(table).where(table.c.table_name == new))
                conn.execute(sa.update(table).where(table.c.table_name == old).values(table_name=new))

    @_routed
    def count_rows(self, table: str) -> int | None:
        if not self.table_exists(table):
            return None
        with self.db.connect() as conn:
            return conn.execute(sa.text(f"SELECT COUNT(*) FROM {self.qualified(table)}")).scalar_one()

    def qualified(self, table: str) -> str:
        prep = self.db.dialect.identifier_preparer
        schema, name = self.split(table)
        if schema:
            return f"{prep.quote_schema(schema)}.{prep.quote(name)}"
        return prep.quote(name)

    @_routed
    def write(self, table: str, batches: Iterable[list[dict[str, Any]]], mode: str = "replace", run_id: int = 0,
              sample: bool = False, **kwargs: Any) -> int:
        """Write record batches into `table` (see _write), dropping its <table>_current view for the
        load (Postgres won't widen a column or drop one a view depends on) and making it again
        afterwards, with any new columns, whether or not the load worked.

        A full load of a table that's already there never drops it: the rows land in a staging table
        first, then the table is emptied (TRUNCATE) and refilled from it, its schema changed with ALTER
        TABLE as needed (see _refill), so views built on it keep working. When other views are built on
        the table or on its _current view (a view saved from the query window, say), the _current view
        is kept too, columns the source no longer has are kept and loaded as NULL (with a warning), and
        the _current view gets any new columns at its end."""
        if self.is_work_table(table):
            return self._write(table, batches, mode, run_id, **kwargs)
        from eyetable import loadlog

        if sample:  # the first rows only: a plain table, whatever the table's settings, marked as a sample
            self._drop_data(table)
            rows = self._write(table, batches, "replace", run_id, plain=True, **kwargs)
            self.refresh_current_view(table)
            self.set_sampled(table, rows)
            return rows
        if self.sampled(table):  # the first real load after a sample: the table starts afresh
            loadlog.step(f"{table} holds a sample; it's replaced by this load")
            try:
                self._drop_data(table)
            except Exception:  # a view is built on the sample: empty it instead, and the load refills it in place
                self._empty(table)
            self.set_sampled(table, None)
        self._merges.kinds = self._merges.views = self._merges.not_deleted = None
        self._merges.warnings = []  # this load's own (an earlier failed load's don't carry over)
        deps = self.dependent_views(table)
        if deps:
            loadlog.step(f"Views are built on {table} ({', '.join(deps)}), so it's loaded in place: its columns "
                         "stay as they are, and its _current view is kept")
        else:
            self.drop_current_view(table)
        try:
            return self._write(table, batches, mode, run_id, in_place_for=deps, **kwargs)
        finally:
            self.refresh_current_view(table)

    def _write(
        self,
        table: str,
        batches: Iterable[list[dict[str, Any]]],
        mode: str = "replace",
        run_id: int = 0,
        *,
        origin: str,
        keep_on_failure: bool = False,
        resume: bool = False,
        in_place_for: list[str] | None = None,
        plain: bool = False,
        whole: bool = True,
    ) -> int:
        """Write record batches into `table` in the data schema; return rows written.

        `origin` is stored in every row's ET_source. `replace` loads into a
        staging table and swaps it in only once every batch has landed, so a
        failed pull never leaves a half-empty table; ET_id restarts at 1 in the
        new table. `append` adds rows to the existing table, continuing ET_id
        and adding columns as needed.

        A replace that fails drops its staging table, unless `keep_on_failure`:
        then the rows written so far stay in it for a retry, which passes
        `resume` to add the rest to them and swap the whole table in.

        Into a history table, a replace also marks the rows that are gone from the
        source (ET_TOMBSTONE, see _merge), unless `whole` is False: the batches are
        only part of the table, so a key missing from them says nothing. A resumed
        load reads just the rest, so it never marks any.
        """
        if mode not in ("replace", "append"):
            raise ValueError(f"unknown write mode {mode!r}")
        key = None if plain else self.history_key(table)
        if key:  # a history table is never replaced: every load merges into it
            return self._merge(table, batches, run_id, origin, key, full=mode == "replace" and whole and not resume)
        from eyetable import loadlog

        target = f"{table}__stg" if mode == "replace" else table
        if resume and not self.table_exists(target):
            raise ValueError(f"the rows kept from the failed load are gone ({target} isn't there any more, "
                             "perhaps a full load ran since); run a full load instead")
        loadlog.step(("Adding to the rows kept in " if resume else "Writing into ") + target
                     + (f", to be swapped in for {table} when every row is in" if mode == "replace" else f" ({mode})"))
        writer = _TableWriter(self, target, fresh=(mode == "replace" and not resume))
        rows = 0
        try:
            for batch in batches:
                meta = {TIMESTAMP_COLUMN: _now(), SOURCE_COLUMN: origin() if callable(origin) else origin, RUN_ID_COLUMN: run_id,
                        TOMBSTONE_COLUMN: 0}
                rows += writer.write(batch, meta)
            writer.finish(reorder=(mode == "replace"))
            self._merges.kinds = {c: k for c, k in writer.columns.items() if c not in META_COLUMNS}
        except BaseException:
            if mode == "replace" and not keep_on_failure:  # don't leave a half-built staging table behind
                self.drop_staging(table)
            raise
        if mode == "replace" and self.table_exists(table) and self._refill(table, target, in_place_for or []):
            loadlog.step(f"Refilled {table} from {target} in place (truncated, not dropped): {rows:,} rows")
        elif mode == "replace":
            prep = self.db.dialect.identifier_preparer
            with self.db.begin() as conn:
                conn.execute(sa.text(f"DROP TABLE IF EXISTS {self.qualified(table)}"))
                self._rename(conn, target, self.split(table)[1])
            loadlog.step(f"Swapped {target} in as {table}: {rows:,} rows, {len(writer.columns) + 1} columns")
        return rows

    def _refill(self, table: str, staged: str, deps: list[str]) -> bool:
        """A full load of a table that's already there: in one transaction, change the table's schema to
        fit the staged load (ALTER TABLE: new columns added, columns widened, columns the source no longer
        has dropped), empty it with TRUNCATE (ET_id starts again at 1) and copy the staged rows in. The
        table itself is never dropped, so views built on it (`deps`, or ones Postgres knows of that eyetable
        didn't spot) keep working. A schema change a view blocks is skipped instead: the column is kept
        (as NULL) or keeps its type (values are cast to it), with a warning. Then drop the staging table.
        If anything fails, the table is as it was.

        SQLite can't change a column's type, and its views never block a DROP TABLE: there a load that
        changes a type or drops a column returns False, and the caller swaps the staging table in."""
        from eyetable import loadlog

        db = self.db
        dialect = db.dialect.name
        q = db.dialect.identifier_preparer.quote
        tgt = {c["name"]: c["type"] for c in self.columns(table)}
        src = {c["name"]: c["type"] for c in self.columns(staged)}
        meta = {ID_COLUMN, *META_COLUMNS, *HISTORY_COLUMNS}
        ddl = lambda t: t.compile(dialect=db.dialect)  # noqa: E731
        # (history columns too: a table whose key was cleared stops keeping history)
        gone = [c for c in tgt if c not in src and c not in {ID_COLUMN, *META_COLUMNS}]
        retyped = {}  # column -> the type it widens to
        for c, typ in src.items():
            if c in tgt and c not in meta and ddl(tgt[c]) != ddl(typ):
                widened = merge_kinds(kind_of(tgt[c]), kind_of(typ))
                if widened != kind_of(tgt[c]):
                    retyped[c] = sa_type(widened)
        if dialect == "sqlite" and (gone or retyped):
            return False
        qt, qs = self.qualified(table), self.qualified(staged)
        cols = [c for c in src if c != ID_COLUMN]
        kept: list[str] = []

        def attempt(conn: sa.Connection, sql_fn: Callable[[], None]) -> bool:
            """Run one schema change in a savepoint; False (and nothing changed) if a view blocks it."""
            try:
                with conn.begin_nested():
                    sql_fn()
                return True
            except Exception:  # e.g. "cannot drop column ... because other objects depend on it"
                return False

        try:
            with db.begin() as conn:
                for c in cols:
                    if c not in tgt:  # a column first seen in this load
                        self._add_column(conn, qt, c, ddl(src[c]))
                        tgt[c] = src[c]
                        loadlog.step(f"New column {c} added to {table}")
                for c, typ in retyped.items():
                    if attempt(conn, lambda c=c, typ=typ: self._alter_type(conn, qt, c, ddl(typ))):
                        tgt[c] = typ
                        loadlog.step(f"Column {c} of {table} widened to {ddl(typ)}")
                    else:
                        self._warn(f"{c} in {table} couldn't be changed to {ddl(typ)} (a view depends on it), so its "
                                   f"values were cast to {ddl(tgt[c])}")
                for c in gone:
                    if not deps and attempt(conn, lambda c=c: conn.execute(sa.text(f"ALTER TABLE {qt} DROP COLUMN {q(c)}"))):
                        loadlog.step(f"Column {c} is no longer in the source, so it was dropped from {table}")
                    else:
                        kept.append(c)
                if dialect == "sqlite":
                    conn.execute(sa.text(f"DELETE FROM {qt}"))  # an INTEGER PRIMARY KEY numbers from 1 again
                else:
                    conn.execute(sa.text(f"TRUNCATE TABLE {qt}" if self.mssql else f"TRUNCATE {qt} RESTART IDENTITY"))

                def value(c: str) -> str:
                    if ddl(tgt[c]) == ddl(src[c]) or dialect == "sqlite":
                        return q(c)
                    return f"CAST({q(c)} AS {ddl(tgt[c])})"

                conn.execute(sa.text(f"INSERT INTO {qt} ({', '.join(q(c) for c in cols)}) "
                                     f"SELECT {', '.join(value(c) for c in cols)} FROM {qs} ORDER BY {q(ID_COLUMN)}"))
                if ACTIVE_COLUMN in kept:  # history columns a view keeps: every row is a current version
                    clock = dt.datetime.now()
                    conn.execute(sa.text(f"UPDATE {qt} SET {q(ACTIVE_COLUMN)} = 1"
                                         + (f", {q(FROM_COLUMN)} = :now" if FROM_COLUMN in kept else "")
                                         + (f", {q(TO_COLUMN)} = :forever" if TO_COLUMN in kept else "")),
                                 {"now": clock.replace(microsecond=clock.microsecond // 1000 * 1000), "forever": FOREVER})
        except Exception as exc:
            self._held_by_type(exc, table, tgt, src, deps)
            because = f" (views depend on it: {', '.join(deps)})" if deps else ""
            raise ValueError(f"{table} couldn't be refilled in place{because}, so it was left as it was: "
                             f"{str(exc).splitlines()[0]}") from exc
        missing = [c for c in kept if c not in HISTORY_COLUMNS]
        if deps or missing:  # else the columns that left were dropped, and drift.py should say so
            self._warn_missing(table, missing, deps)
        with db.begin() as conn:
            conn.execute(sa.text(f"DROP TABLE IF EXISTS {qs}"))
        return True

    @_routed
    def _drop_data(self, table: str) -> None:
        """Drop a table's data (and its _current view), keeping its settings."""
        self.drop_current_view(table)
        with self.db.begin() as conn:
            conn.execute(sa.text(f"DROP TABLE IF EXISTS {self.qualified(table)}"))

    def _empty(self, table: str) -> None:
        """Take every row out of a table (ET_id starts again at 1), keeping the table and its views."""
        if not self.table_exists(table):
            return
        qt = self.qualified(table)
        with self.db.begin() as conn:
            if self.db.dialect.name == "sqlite":
                conn.execute(sa.text(f"DELETE FROM {qt}"))
            else:
                conn.execute(sa.text(f"TRUNCATE TABLE {qt}" if self.mssql else f"TRUNCATE {qt} RESTART IDENTITY"))

    def drop_staging(self, table: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.text(f"DROP TABLE IF EXISTS {self.qualified(table + '__stg')}"))

    @_routed
    def trim_staging(self, table: str, keep: int) -> int:
        """Keep the first `keep` rows of a table's staging table (the pages that were complete);
        returns how many rows it then holds."""
        stg = table + "__stg"
        if not self.table_exists(stg):
            return 0
        q, idc = self.qualified(stg), self.db.dialect.identifier_preparer.quote(ID_COLUMN)
        with self.db.begin() as conn:
            conn.execute(sa.text(f"DELETE FROM {q} WHERE {idc} NOT IN "
                                 f"(SELECT {idc} FROM (SELECT {idc} FROM {q} ORDER BY {idc} LIMIT :n) k)"), {"n": keep})
            return conn.execute(sa.text(f"SELECT COUNT(*) FROM {q}")).scalar_one()

    @_routed
    def read_table(self, table: str, limit: int | None = None) -> list[dict[str, Any]]:
        schema, name = self.split(table)
        reflected = sa.Table(
            name,
            sa.MetaData(),
            sa.Column(TIMESTAMP_COLUMN, UTCDateTime()),
            schema=schema,
            autoload_with=self.db,
        )
        query = sa.select(reflected).order_by(reflected.c[ID_COLUMN]).limit(limit)
        with self.db.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(query)]


class _TableWriter:
    """Creates and evolves one data table as batches arrive.

    A new table is created from the first batch, so its columns run ET_id, the
    source's columns, then ET_timestamp, ET_source, ET_run_id, ET_TOMBSTONE. A column first
    seen later can only be added at the end; finish(reorder=True) then rebuilds
    the table in that order (a replace's staging table, before it's swapped in).
    """

    def __init__(self, store: CoreStore, table: str, fresh: bool):
        self.store = store
        self.table = table
        self.columns: dict[str, str] = {}  # column name -> kind, for every column we insert into
        self.key_to_column: dict[str, str] = {}
        self.pending = False  # created with the first batch, so its columns come first
        self.out_of_order = False  # a source column was added after the ET columns

        qualified = store.qualified(table)
        self.schema, self.name = store.split(table)
        insp = sa.inspect(store.db)
        exists = insp.has_table(self.name, schema=self.schema)
        if exists and fresh:
            with store.db.begin() as conn:
                conn.execute(sa.text(f"DROP TABLE {qualified}"))
            exists = False
        if exists:
            existing = insp.get_columns(self.name, schema=self.schema)
            if ID_COLUMN not in {c["name"] for c in existing}:
                raise ValueError(f"{table} has no {ID_COLUMN} column; ingest it with mode=replace once to rebuild it")
            for col in existing:
                if col["name"] != ID_COLUMN:  # the database assigns ET_id
                    self.columns[col["name"]] = kind_of(col["type"])
            if TOMBSTONE_COLUMN not in self.columns:  # made before there were tombstones
                with store.db.begin() as conn:
                    store._add_tombstone(conn, table)
                self.columns[TOMBSTONE_COLUMN] = META_COLUMNS[TOMBSTONE_COLUMN]
        else:
            self.pending = True
        self._rebuild()

    def _create(self, name: str, data: dict[str, str]) -> None:
        """A table of ET_id, the source's columns (`data`), then the other ET columns (`name`: a bare
        name, in this writer's schema)."""
        self.store.ensure_schema(self.schema)
        cols = [
            # BIGINT identity on Postgres; SQLite only auto-numbers an INTEGER PRIMARY KEY.
            sa.Column(
                ID_COLUMN,
                sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
                sa.Identity(start=1, increment=1, always=True),
                primary_key=True,
            ),
            *(sa.Column(n, sa_type(k)) for n, k in data.items()),
            *(sa.Column(n, sa_type(k), nullable=False) for n, k in META_COLUMNS.items()),
        ]
        sa.Table(name, sa.MetaData(), *cols, schema=self.schema).create(self.store.db)

    def _create_from(self, kinds: dict[str, str | None]) -> None:
        data = {self._column_for(key): kind or "text" for key, kind in kinds.items()}
        self._create(self.name, data)
        self.columns = {**data, **META_COLUMNS}
        self.pending = False
        self._rebuild()

    def finish(self, reorder: bool = False) -> None:
        """Create the table if no rows came; with `reorder`, put late columns before the ET ones."""
        if self.pending:
            self._create_from({})
        if not (reorder and self.out_of_order):
            return
        from eyetable import loadlog

        loadlog.step(f"Rebuilding {self.table} so columns that arrived late sit before the ET_ columns")
        db, prep = self.store.db, self.store.db.dialect.identifier_preparer
        data = {n: k for n, k in self.columns.items() if n not in META_COLUMNS}
        temp_name = f"et_reorder_{secrets.token_hex(6)}"
        self._create(temp_name, data)
        temp = self.store.ref(self.schema, temp_name)
        names = ", ".join(prep.quote(c) for c in [ID_COLUMN, *data, *META_COLUMNS])
        overriding = " OVERRIDING SYSTEM VALUE" if db.dialect.name == "postgresql" else ""
        with db.begin() as conn:
            if db.dialect.name == "mssql":  # ET_id is given, not numbered
                conn.execute(sa.text(f"SET IDENTITY_INSERT {self.store.qualified(temp)} ON"))
            conn.execute(sa.text(f"INSERT INTO {self.store.qualified(temp)} ({names}){overriding} "
                                 f"SELECT {names} FROM {self.store.qualified(self.table)} ORDER BY {prep.quote(ID_COLUMN)}"))
            if db.dialect.name == "mssql":
                conn.execute(sa.text(f"SET IDENTITY_INSERT {self.store.qualified(temp)} OFF"))
            if db.dialect.name == "postgresql":  # the copied ET_ids were given, so move the counter past them
                conn.execute(sa.text(
                    f"SELECT setval(pg_get_serial_sequence(:t, :c), COALESCE(MAX({prep.quote(ID_COLUMN)}), 1), "
                    f"MAX({prep.quote(ID_COLUMN)}) IS NOT NULL) FROM {self.store.qualified(temp)}"
                ), {"t": self.store.qualified(temp), "c": ID_COLUMN})
            conn.execute(sa.text(f"DROP TABLE {self.store.qualified(self.table)}"))
            self.store._rename(conn, temp, self.name)
        self.columns = {**data, **META_COLUMNS}
        self.out_of_order = False
        self._rebuild()

    def _rebuild(self) -> None:
        cols = [sa.column(n, sa_type(k)) for n, k in self.columns.items()]
        self._table = sa.table(self.name, *cols, schema=self.schema)

    def _column_for(self, key: str) -> str:
        if key not in self.key_to_column:
            name = key if key == STATEMENT_COLUMN else column_name(key)
            if name.lower() in RESERVED_COLUMNS:
                name = f"{name}_src"
            taken = set(self.key_to_column.values())
            base, n = name, 2
            while name in taken:
                name, n = f"{base}_{n}", n + 1
            self.key_to_column[key] = name
        return self.key_to_column[key]

    def _evolve(self, kinds: dict[str, str | None]) -> None:
        db = self.store.db
        prep = db.dialect.identifier_preparer
        qualified = self.store.qualified(self.table)
        changed = False
        with db.begin() as conn:
            for key, kind in kinds.items():
                col = self._column_for(key)
                if col not in self.columns:
                    kind = kind or "text"
                    ddl = sa_type(kind).compile(dialect=db.dialect)
                    self.store._add_column(conn, qualified, col, ddl)
                    from eyetable import loadlog

                    loadlog.step(f"New column {col} ({kind}) added to {self.table}")
                    self.columns[col] = kind
                    self.out_of_order = self.out_of_order or any(m in self.columns for m in META_COLUMNS)
                    changed = True
                    continue
                current = self.columns[col]
                widened = merge_kinds(current, kind)
                if widened != current:
                    # SQLite is dynamically typed, so only the bookkeeping changes there.
                    if db.dialect.name != "sqlite":
                        try:
                            self.store._alter_type(conn, qualified, col, sa_type(widened).compile(dialect=db.dialect))
                        except sa.exc.DBAPIError as exc:  # Postgres won't, while a view uses the column
                            self.store._held_by_type(exc, self.table, {col: sa_type(current)}, {col: sa_type(widened)},
                                                     self.store.dependent_views(self.table))
                            raise
                    self.columns[col] = widened
                    changed = True
        if changed:
            self._rebuild()

    def write(self, records: list[dict[str, Any]], meta: dict[str, Any]) -> int:
        if not records:
            return 0
        kinds = infer_columns(records)
        if self.pending:
            self._create_from(kinds)
        self._evolve(kinds)
        rows = []
        for record in records:
            row = {c: None for c in self.columns}
            row.update(meta)
            for key, value in record.items():
                col = self.key_to_column[key]
                row[col] = coerce(value, self.columns[col])
            rows.append(row)
        with self.store.db.begin() as conn:
            conn.execute(sa.insert(self._table), rows)
        return len(rows)


class DataStore(CoreStore):
    """A destination's database (see destinations.py): CoreStore's data operations run on it, while
    everything else (sources, runs, keys, history flags, ...) stays in eyetable's own database, the
    `core` store. Shares the core's per-thread load notes, so the Engine reads them as usual."""

    def __init__(self, core: CoreStore, engine: sa.Engine, schema: str, dest_id: str):  # noqa: D107
        self.__dict__.update(core.__dict__)
        self.core = core
        self.dest_id = dest_id
        self.db = engine
        self.data_schema = None if engine.dialect.name == "sqlite" else schema  # SQLite has no schemas
        self.schema_hooks = []
        self._schemas_made = set()
        self._dest_stores = {}

    def data_for(self, table: str) -> "CoreStore":
        return self


# Everything that isn't a data operation is eyetable's own bookkeeping: a DataStore asks the core.
_DATA_OPERATIONS = {
    "write", "_write", "_merge", "_merge_into", "_add_history_columns", "_add_tombstone", "replace_statements", "_swap_statements",
    "_refill", "replace_older", "delete_run_rows", "drop_staging", "trim_staging", "table_exists", "columns",
    "count_rows", "read_table", "max_value", "archive_table", "refresh_current_view", "drop_current_view",
    "dependent_views", "current_view", "current_rows", "ensure_schema", "qualified", "split", "ref", "is_work_table",
    "_warn", "_warn_missing", "_held_by_type", "take_load_facts", "take_merge_stats", "take_load_warnings", "mssql", "_add_column", "_alter_type",
    "_rename", "_text_sql", "_distinct", "data_for", "_base_table", "_drop_data", "as_of_function",
}


def _ask_core(name: str) -> Callable:
    def call(self, *args, **kwargs):
        return getattr(self.core, name)(*args, **kwargs)

    call.__name__ = name
    return call


for _name, _value in list(vars(CoreStore).items()):
    if callable(_value) and not _name.startswith("__") and _name not in _DATA_OPERATIONS:
        setattr(DataStore, _name, _ask_core(_name))
