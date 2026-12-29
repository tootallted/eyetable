"""The eyetable engine: register sources, discover their datasets, ingest them."""

import csv
import datetime as dt
import io
import logging
import os
import threading
import traceback
from contextlib import contextmanager
from collections.abc import Callable, Collection, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from eyetable import drift, filesets, gsheets, incremental, keys, loadlog, saved, targets
from eyetable import resume as resuming
from eyetable.connectors import Connector, build_connector
from eyetable.connectors.file import DATASET_KEY, FileConnector
from eyetable.credentials import decrypt_secrets, env_refs, key_ring, resolve_env
from eyetable.identifiers import SOURCE_NAME, table_name
from eyetable.models import ColumnInfo, DatasetInfo
from eyetable.statements import expand as expand_statements
from eyetable.store import STATEMENT_COLUMN, CoreStore, SourceNotFound
from eyetable.types import infer_columns

log = logging.getLogger(__name__)

# The progress callback of the load running on this thread (see Engine.reporting).
_local = threading.local()
Progress = Callable[[str, int], None]  # (table, rows written so far)

# Source types whose data is one table, <source>__data, loaded by pushing data in
# (a dropped file, a Google Sheet tab) rather than by a connector pulling it.
SINGLE_TABLE_TYPES = ("file", "gsheet", "curl", "dbtable")

ConnectorFactory = Callable[[str, dict[str, Any]], Connector]


@dataclass
class RunResult:
    run_id: int
    dataset_key: str
    table: str
    status: str  # "succeeded" | "failed" | "held" (nothing loaded, on purpose: drift.py) | "skipped" (the table is hidden in Sources)
    rows: int
    error: str | None = None
    upload_id: int | None = None
    mode: str = "replace"  # "replace" | "append" | "incremental" | "sample"
    since: Any = None  # an incremental load's starting point: the largest value loaded before it
    replaced: int = 0  # older copies of rows an incremental load replaced (by natural key)
    detail: str | None = None  # a failure's full traceback, for the load queue's details
    note: str | None = None  # how it was read, when that's worth saying (in parts, say)
    warnings: list[str] = field(default_factory=list)  # what changed since the load before (drift.py)
    # a failed full load of an API source that kept its complete pages: what a retry needs
    # ({key, table, state, rows, pages, where}; see Engine.resume)
    resume: dict[str, Any] | None = None


class UnknownDataset(KeyError):
    pass


@dataclass
class SheetTabPlan:
    tab: str
    index: int
    source: str
    table: str
    columns: int
    rows: int
    exists: bool  # this tab was loaded before; it will be replaced or appended to
    problem: str | None = None  # why this tab can't be loaded


@dataclass
class SheetLoad:
    title: str
    spreadsheet_id: str
    url: str
    tabs: list[SheetTabPlan] = field(default_factory=list)
    results: list[RunResult] = field(default_factory=list)


def _csv_snapshot(headers: list[str], records: list[dict[str, Any]]) -> bytes:
    out = io.StringIO()
    writer = csv.writer(out)  # csv's default line ending is \r\n
    writer.writerow(headers)
    for r in records:
        writer.writerow(["" if r[h] is None else (r[h].isoformat() if isinstance(r[h], (dt.date, dt.time)) else r[h]) for h in headers])
    return out.getvalue().encode("utf-8")


MAX_WARNINGS = 10  # kept on a table until someone has seen them
SAMPLE_ROWS = 20  # how many rows a sample loads (Engine.sample_table)

class Engine:
    def __init__(
        self,
        store: CoreStore,
        connector_factory: ConnectorFactory = build_connector,
        environ: Mapping[str, str] | None = None,
        scan_keys: str = "inline",
        server_files: "bool | list[str]" = True,
    ):
        """`scan_keys`: after each load, scan the table for key candidates "inline" (before
        the load returns), in the "background" (the API server, so a load isn't held up), or "off"."""
        if scan_keys not in ("inline", "background", "off"):
            raise ValueError(f"unknown scan_keys {scan_keys!r}")
        self.store = store
        self._factory = connector_factory
        self._environ = environ
        self.server_files = server_files  # whether sources may read folders on the server, or which (filesets.py)
        if self.secret_key and not store.secret_key:
            store.secret_key = self.secret_key  # to open destinations' stored connections
        self._scan_keys = scan_keys
        self._scans: ThreadPoolExecutor | None = None

    @contextmanager
    def reporting(self, progress: "Progress | None"):
        """While inside, every load on this thread calls progress(table, rows so far): 0 as a
        table starts, then after each batch. The callback may raise to stop the load."""
        previous = getattr(_local, "progress", None)
        _local.progress = progress
        try:
            yield
        finally:
            _local.progress = previous

    @staticmethod
    def _counted(table: str, batches):
        progress = getattr(_local, "progress", None)
        watch = _local.watch = drift.Watch()  # what this load's rows look like, for _done
        batches = watch.over(batches)
        if progress is None and resuming.current() is None:
            return batches

        def counted():
            rows = 0
            if progress:
                progress(table, 0)
            for batch in batches:
                rows += len(batch)
                yield batch
                resuming.counted(len(batch))  # written by now: a mark after this keeps it
                if progress:
                    progress(table, rows)

        return counted()

    def scan_keys(self, table: str) -> None:
        """Scan a just-loaded table for the columns that could be its key (see keys.py)."""
        if self._scan_keys == "off":
            return
        if self._scan_keys == "background":
            if self._scans is None:
                self._scans = ThreadPoolExecutor(max_workers=1, thread_name_prefix="eyetable-keys")
            self._scans.submit(self._scan_quietly, table)
        else:
            self._scan_quietly(table)

    def _scan_quietly(self, table: str) -> None:
        # A scan only informs; it must never fail the load it follows.
        try:
            keys.scan_and_save(self.store, table)
        except Exception:
            log.exception("key scan of %s failed", table)

    @property
    def secret_key(self) -> str | None:
        """EYETABLE_SECRET_KEY: encrypts secrets kept in source configs (and any older keys that still
        open them, see credentials.key_ring)."""
        return key_ring(self._environ)

    def _resolve(self, config: dict[str, Any], also: Collection[str] = ()) -> dict[str, Any]:
        """A source's config with its ${NAME} references filled in, from the settings approved for sources."""
        if not env_refs(config):
            return config
        return resolve_env(config, self._environ, self.store.approved_env() | set(also))

    def _open(self, type_: str, config: dict[str, Any], also: Collection[str] = ()) -> Connector:
        opened = saved.open_config(self.store, self._resolve(config, also), self.secret_key)
        if self._factory is build_connector:
            return build_connector(type_, opened, self.store.network)
        return self._factory(type_, opened)

    def connector(self, source: str) -> Connector:
        src = self.store.get_source(source)
        opened = self._open(src.type, src.config)
        uses = saved.used_in(src.config)
        if uses:
            try:
                self.store.note_saved_use(uses.values(), f"source:{source}")
            except Exception:  # two loads at once; the other one wrote it
                log.debug("couldn't note what %s used", source, exc_info=True)
        return opened

    def _use_saved(self, config: dict[str, Any], uses: dict[str, str] | None) -> dict[str, Any]:
        """The config with these places ({place: name}) using saved secrets instead of their own."""
        from eyetable.curl import auth_scheme

        for place, name in (uses or {}).items():
            if self.store.saved_value(name) is None:
                raise ValueError(f"there's no saved secret named {name}")
            held = config.get("password") if place == "password" else (config.get("variables") or {}).get(place)
            if place != "password" and held is None:
                raise ValueError(f"the request has no {place}")
            now = saved.read(held)
            scheme = now[1] if now else auth_scheme(decrypt_secrets(held, self.secret_key)) if place != "password" else None
            config = saved.put(config, place, saved.ref(name, scheme))
        return config

    def add_source(
        self, name: str, type_: str, config: dict[str, Any], replace: bool = False, verify: bool = True,
        approve_env: Collection[str] = (),
    ) -> None:
        """Register a source. `config` may hold `${NAME}` secret references, to settings approved for
        sources; `approve_env` approves more, for someone who controls the server itself."""
        if not SOURCE_NAME.match(name):
            raise ValueError("source names are lowercase letters, digits and _, starting with a letter")
        if not replace and self.store.source_exists(name):
            raise ValueError(f"source {name!r} already exists (pass replace=True to overwrite)")
        if verify:
            with self._open(type_, config, also=approve_env) as conn:
                conn.test()
        if approve_env:
            self.store.approve_env(approve_env)
        self.store.save_source(name, type_, config)

    def ingest_upload(
        self,
        source: str,
        filename: str,
        content: bytes,
        mode: str = "replace",
        create: bool = False,
        keep_file: bool = True,
        whole: bool = True,
    ) -> RunResult:
        """Load an uploaded file into a file source's table.

        With `create`, the file source is registered first; otherwise it must
        already exist, and `mode` says whether this version of the file
        replaces the table's contents or is appended to them. The file is
        parsed before anything is registered or written, so a bad file
        changes nothing except being rejected. `keep_file=False` is for
        replaying a file that is already stored (a reload).
        """
        if mode not in ("replace", "append"):
            raise ValueError(f"mode must be replace or append, got {mode!r}")
        config = {"format": "csv"}
        if not create:
            src = self.store.get_source(source)
            if src.type != "file":
                raise ValueError(f"{source!r} is a {src.type} source; files can only be loaded into file sources")
            config = src.config
            if config.get("pattern") and keep_file:
                raise ValueError(f"{source} reads {config['pattern']} from {config.get('folder')} on the server; "
                                 "put the file in that folder and reload, rather than uploading it")
        conn = FileConnector(self._resolve(config), content=content, filename=filename)
        [dataset] = conn.discover()  # parses, raising on an unreadable file
        if create:
            self.add_source(source, "file", config)

        upload_id = self.store.save_upload(source, filename, content, mode) if keep_file else None
        dataset.detail["upload_id"] = upload_id
        table = targets.table_for(self.store.get_source(source), dataset.name)
        run_id = self.store.start_run(source, DATASET_KEY, table, mode)
        if upload_id is not None:
            self.store.link_upload(upload_id, run_id)
        try:
            rows = self.store.write(
                table, self._counted(table, conn.read(DATASET_KEY)), mode, run_id, origin=f"{source} - {conn.origin(DATASET_KEY)}",
                whole=whole,
            )
        except Exception as exc:
            failed = self._failed(run_id, table, exc)
            return RunResult(run_id, DATASET_KEY, table, **failed, upload_id=upload_id, detail=traceback.format_exc())
        done = self._done(run_id, table, rows, full=mode == "replace")
        self.store.save_catalog(source, [dataset])
        self.scan_keys(table)
        return RunResult(run_id, DATASET_KEY, table, "succeeded", upload_id=upload_id, **done)

    def plan_gsheet(self, book: gsheets.Workbook) -> SheetLoad:
        """What loading this spreadsheet would do, tab by tab, without changing anything."""
        load = SheetLoad(book.title, book.spreadsheet_id, book.url)
        taken: set[str] = set()
        for tab in book.tabs:
            name = base = gsheets.source_name(book.title, tab.title)
            n = 2
            while name in taken:  # two tabs whose names differ only in punctuation
                name = gsheets.make_source_name(f"{base}_{n}")
                n += 1
            taken.add(name)
            plan = SheetTabPlan(tab.title, tab.index, name, self._table_of(name),
                                len(tab.headers), len(tab.records), exists=False)
            if not tab.headers:
                plan.problem = "the tab is empty"
            else:
                try:
                    src = self.store.get_source(name)
                except SourceNotFound:
                    pass
                else:
                    if src.type != "gsheet" or src.config.get("spreadsheet_id") != book.spreadsheet_id:
                        plan.problem = f"a different source is already named {name}"
                    else:
                        plan.exists = True
            load.tabs.append(plan)
        return load

    def ingest_gsheet(
        self,
        url: str,
        mode: str = "replace",
        fetch: Callable[[str], gsheets.Workbook] = gsheets.fetch_workbook,
    ) -> SheetLoad:
        """Load every tab of a Google Sheet, each into its own source "<file>_<tab>".

        Tabs seen for the first time become new sources; tabs loaded before are
        replaced or appended to, per `mode`. A tab that can't be loaded (empty,
        or its name is taken by another source) is reported and skipped.
        """
        if mode not in ("replace", "append"):
            raise ValueError(f"mode must be replace or append, got {mode!r}")
        book = fetch(url)
        load = self.plan_gsheet(book)
        tabs = {t.index: t for t in book.tabs}
        for plan in load.tabs:
            if plan.problem:
                load.results.append(RunResult(0, plan.tab, plan.table, "skipped", 0, plan.problem))
                continue
            tab = tabs[plan.index]
            tab_mode = mode if plan.exists else "replace"
            if not plan.exists:
                if not SOURCE_NAME.match(plan.source):
                    load.results.append(RunResult(0, plan.tab, plan.table, "skipped", 0, f"{plan.source} is not a valid source name"))
                    continue
                self.store.save_source(plan.source, "gsheet", {
                    "spreadsheet_id": book.spreadsheet_id, "published": book.published, "url": book.url,
                    "file_title": book.title, "tab_title": tab.title,
                    **({"provider": book.provider} if book.provider != "google" else {}),
                })
            load.results.append(self._load_sheet_tab(book, tab, plan.source, plan.table, tab_mode))
        return load

    def _load_sheet_tab(self, book: gsheets.Workbook, tab: gsheets.Tab, source: str, table: str, mode: str,
                        extra: list[dict[str, str]] | None = None) -> RunResult:
        label = f"{book.title} / {tab.title}"
        upload_id = self.store.save_upload(source, f"{label}.csv", _csv_snapshot(tab.headers, tab.records), mode)
        run_id = self.store.start_run(source, DATASET_KEY, table, mode)
        self.store.link_upload(upload_id, run_id)
        batches = (tab.records[i : i + 1000] for i in range(0, len(tab.records), 1000))
        try:
            rows = self.store.write(table, self._counted(table, batches), mode, run_id, origin=f"{source} - {label}")
        except Exception as exc:
            failed = self._failed(run_id, table, exc)
            return RunResult(run_id, tab.title, table, **failed, upload_id=upload_id, detail=traceback.format_exc())
        done = self._done(run_id, table, rows, full=mode == "replace", extra=extra)
        self.scan_keys(table)
        kinds = infer_columns(tab.records)
        self.store.save_catalog(source, [DatasetInfo(
            key=DATASET_KEY, name=DATASET_KEY, kind="sheet",
            columns=[ColumnInfo(h, kinds.get(h) or "text") for h in tab.headers],
            row_count=len(tab.records),
            detail={"spreadsheet_id": book.spreadsheet_id, "file_title": book.title, "tab_title": tab.title,
                    "url": book.url, "upload_id": upload_id},
        )])
        return RunResult(run_id, tab.title, table, "succeeded", upload_id=upload_id, **done)

    def load_curl(
        self,
        text: str,
        name: str,
        mode: str = "replace",
        all_pages: bool = True,
        client: Any = None,
        page_size: int | None = None,
        next_field: str | None = None,
        records_field: str | None = None,
        certificate: dict[str, Any] | None = None,
    ) -> list[RunResult]:
        """Make (or update) source `name` from a curl command and load it.

        The request is sent once to learn its paging (unless `all_pages` is off),
        the source is saved with its secrets encrypted, and every page is loaded.
        `page_size` (the API's fixed rows per page), `next_field` (where the
        next-page link is) and `records_field` (where the rows are) override
        what the first response suggests, and are kept for reloads, as is
        `certificate`, a client certificate (see eyetable.tls.client_cert).
        A source loaded before keeps its name and is replaced or appended to.
        """
        from eyetable import curl

        if mode not in ("replace", "append"):
            raise ValueError(f"mode must be replace or append, got {mode!r}")
        if not SOURCE_NAME.match(name or ""):
            raise ValueError("source names are lowercase letters, digits and _, starting with a letter")
        existing = self.store.get_source(name) if self.store.source_exists(name) else None
        if existing and existing.type != "curl":
            raise ValueError(f"{name!r} is already a {existing.type} source; pick another name")
        req, config, secrets = curl.prepare(text, self.secret_key, certificate)
        response, payload, _ = curl.probe(req, config, secrets, client, certificate, self.store.network)
        curl.settle(req, config, response, payload, all_pages=all_pages, page_size=page_size,
                    next_field=next_field, records_field=records_field)
        self.store.save_source(name, "curl", config)
        self.discover(name)
        return self.ingest(name, mode=mode if existing else "replace")

    def update_db_source(
        self,
        name: str,
        connection: str | None = None,
        password: str | None = None,
        schema: str | None = None,
        table: str | None = None,
        test: bool = True,
        use: dict[str, str] | None = None,
    ) -> list[str]:
        """Change a database table source's connection (or schema/table), keeping its name and table.

        A connection string without a password keeps the stored one; `password`
        replaces it. With `test`, nothing is saved unless the table can be read.
        """
        from eyetable import dbconnect
        from eyetable.credentials import encrypt_secret

        src = self.store.get_source(name)
        if src.type != "dbtable":
            raise ValueError(f"{name} isn't a database table source")
        config = dict(src.config)
        if connection and connection.strip():
            prepared = dbconnect.prepare(connection, self.secret_key)
            fresh = dict(prepared.config)
            if "password" not in fresh and config.get("password"):
                fresh["password"] = config["password"]
            kept = {k: config[k] for k in ("schema", "table", "kind", "tables") if k in config}
            config = {**fresh, **kept, "label": prepared.label}
        if password:
            config["password"] = encrypt_secret(password, self.secret_key)
        if set(use or {}) - {"password"}:
            raise ValueError("a database's saved secret goes in its password")
        config = self._use_saved(config, use)
        if (schema and schema.strip()) or (table and table.strip()):
            items = dbconnect.db_tables(config)
            if len(items) > 1:
                raise ValueError("this source loads several tables; choose them under Tables instead")
            item = {**items[0]}
            item["schema"] = schema.strip() if schema and schema.strip() else item["schema"]
            item["table"] = table.strip() if table and table.strip() else item["table"]
            config.update(schema=item["schema"], table=item["table"])
            if config.get("tables"):
                config["tables"] = [item]
        if test:
            with self._open("dbtable", config) as conn:
                conn.discover()
        self.store.save_source(name, "dbtable", config)
        warnings = []
        if test:
            self.discover(name)
        else:
            warnings.append("Saved without checking the connection; the next load will show whether it works.")
        return warnings

    def set_db_tables(self, name: str, chosen: list[dict[str, str]]) -> dict[str, Any]:
        """Make a database source load exactly the `chosen` tables and views ({schema, name, kind}).

        New ones are loaded now; ones no longer chosen are taken out, and their
        loaded tables deleted. Every chosen one must be readable before anything
        changes. Returns what was added and removed, and the new ones' load results.
        """
        from eyetable import dbconnect

        src = self.store.get_source(name)
        if src.type != "dbtable":
            raise ValueError(f"{name} isn't a database table source")
        if not chosen:
            raise ValueError("choose at least one table or view")
        current = dbconnect.db_tables(src.config)
        items = dbconnect.choose_tables(current, chosen)
        keys = {i["key"] for i in items}
        removed = [i for i in current if i["key"] not in keys]
        added = [i for i in items if i not in current]
        config = {**src.config, "tables": items, "schema": items[0]["schema"], "table": items[0]["table"],
                  "kind": items[0]["kind"]}
        with self._open("dbtable", config) as conn:
            datasets = conn.discover()  # all of them must be readable
        self.store.save_source(name, "dbtable", config)
        self.store.save_catalog(name, datasets)
        for item in removed:
            self.store.drop_table(item.get("target") or table_name(name, item["name"]))
        results = self.ingest(name, keys=[i["key"] for i in added]) if added else []
        return {"added": [i["key"] for i in added], "removed": [i["key"] for i in removed], "results": results}

    def update_curl_source(
        self,
        name: str,
        command: str | None = None,
        secrets: dict[str, str] | None = None,
        certificate: dict[str, Any] | None = None,
        remove_certificate: bool = False,
        test: bool = True,
        use: dict[str, str] | None = None,
    ) -> list[str]:
        """Change a curl source's request, secrets or client certificate, keeping its name and table.

        A new command keeps the source's paging, rows field, certificate and set
        of statements (the set is dropped if it no longer fits). With `test`, the
        request is sent once and nothing is saved unless it works.
        """
        import httpx

        from eyetable import curl
        from eyetable.credentials import encrypt_secret

        src = self.store.get_source(name)
        if src.type != "curl":
            raise ValueError(f"{name} isn't a curl source")
        config = {**src.config, "variables": dict(src.config.get("variables") or {})}
        warnings: list[str] = []
        if command and command.strip():
            _, fresh, _ = curl.prepare(command, self.secret_key)
            for key in ("pagination", "records_path", "client_cert", "timeout"):
                if key in config:
                    fresh[key] = config[key]
            plan = config.get("statements")
            if plan:
                try:
                    fresh["statements"] = curl.clean_statements(fresh, plan)
                except ValueError as exc:
                    warnings.append(f"The set of statements no longer fits the request ({exc}), so it was removed.")
            config = fresh
        for secret, value in (secrets or {}).items():
            if not value:
                continue
            if secret not in config["variables"]:
                raise ValueError(f"the request has no {secret}")
            # "Bearer abc" was stored whole; a new token on its own keeps the "Bearer "
            now = saved.read(config["variables"][secret])
            scheme = now[1] if now else curl.auth_scheme(decrypt_secrets(config["variables"][secret], self.secret_key))
            if scheme and not curl.auth_scheme(value):
                value = scheme + value.strip()
            config["variables"][secret] = encrypt_secret(value, self.secret_key)
        if "password" in (use or {}):
            raise ValueError("the request has no password")
        config = self._use_saved(config, use)
        url = curl.stored_request(config)["url"]
        if remove_certificate:
            config.pop("client_cert", None)
        if certificate:
            curl.attach_certificate(config, certificate, url, self.secret_key)
        elif config.get("client_cert") and not curl.covers(config["client_cert"], url):
            warnings.append(f"The client certificate is for {config['client_cert']['host']}, which this request "
                            "doesn't call, so it won't be sent.")
        if test:
            try:
                with self._open("curl", config) as conn:
                    conn.fetch(curl.REQUEST_NAME)
            except httpx.HTTPError as exc:
                raise ValueError(curl.http_problem(exc)) from None
        else:
            warnings.append("Saved without checking the connection; the next load will show whether it works.")
        self.store.save_source(name, "curl", config)
        return warnings

    def load_db_objects(
        self,
        connection: str,
        items: list[dict[str, str]],
        mode: str = "replace",
        jump: str | None = None,
    ) -> list[dict[str, Any]]:
        """Make one source per chosen table/view of a database and load each.

        `items` are {"schema", "name", "kind", "source"}. A source loaded before
        (same name, database table type) is replaced or appended to; one name
        clashing with another kind of source is reported and skipped. Each item
        is loaded on its own, so one failing doesn't stop the rest.
        """
        from eyetable import dbconnect

        if mode not in ("replace", "append"):
            raise ValueError(f"mode must be replace or append, got {mode!r}")
        prepared = dbconnect.prepare(connection, self.secret_key)
        out = []
        for item in items:
            name = item.get("source", "")
            entry: dict[str, Any] = {"schema": item["schema"], "name": item["name"], "source": name,
                                     "status": "failed", "rows": 0, "error": None}
            out.append(entry)
            if not SOURCE_NAME.match(name):
                entry["error"] = "source names are lowercase letters, digits and _, starting with a letter"
                continue
            existing = self.store.get_source(name) if self.store.source_exists(name) else None
            if existing and existing.type != "dbtable":
                entry["error"] = f"{name} is already a {existing.type} source; pick another name"
                continue
            config = dbconnect.source_config(prepared, item["schema"], item["name"], item.get("kind", "table"))
            if jump:  # reached through a jump box (jumpbox.py)
                config["jump"] = jump
            try:
                self.store.save_source(name, "dbtable", config)
                self.discover(name)
                results = self.ingest(name, mode=mode if existing else "replace")
            except Exception as exc:
                entry["error"] = str(exc).strip("'\"") or type(exc).__name__
                continue
            failed = [r for r in results if r.status != "succeeded"]
            entry.update(status="failed" if failed else "succeeded", rows=sum(r.rows for r in results),
                         error="; ".join(r.error or "" for r in failed) or None)
        return out

    def reload_source(
        self,
        source: str,
        sheet_fetch: Callable[[str], gsheets.Workbook] = gsheets.fetch_workbook,
        incremental: bool | str = False,
        table: str | None = None,
    ) -> list[RunResult]:
        """Load a source's data again, so its table (and last-loaded time) is fresh.

        * file: the stored files are replayed from the last replace onward, so a
          table built from a replace plus appends comes back exactly as it was.
        * gsheet: the tab is fetched again and replaces the table.
        * database / postman: every readable dataset is pulled again (replace).

        With `incremental`, only rows past each table's incremental column are
        loaded (see incremental.py); tables without one are left alone. With
        `incremental="auto"`, tables with an incremental column load incrementally and
        every other table (file sources included) loads in full. `table`
        loads just that one of a database source's tables.
        """
        src = self.store.get_source(source)
        auto = incremental == "auto"
        if auto:  # per table: incremental where set up, full elsewhere
            chosen = self.store.increments()
            incremental = src.type != "file" and (any(t in chosen for t in targets.tables(src))
                                                  or targets.statement_window(src) is not None)
            if incremental and src.type != "dbtable":
                incremental = True  # its one table has an incremental column
            elif src.type == "dbtable" and incremental:
                incremental = "auto"
        loadlog.step(f"{'Incremental where set up, full elsewhere:' if incremental == 'auto' else 'Incremental' if incremental else 'Full'}"
                     f" load of {source} ({src.type} source)"
                     + (f", table {table}" if table else ""))
        if incremental and src.type == "file":
            raise incremental_problem("a file source gets new rows by loading a file with Append; there is nothing to fetch")
        keys_ = None
        if table is not None:
            if src.type == "dbtable":
                from eyetable import dbconnect

                keys_ = [e["key"] for e in targets.entries(src) if e["ref"] == table]
                if not keys_:
                    raise ValueError(f"{source} has no table {table}")
            elif table != targets.table_for(src):
                raise ValueError(f"{source} has no table {table}")
        # Tables hidden in Sources are skipped by every load: groups, schedules, the queue.
        hidden = self.store.hidden()
        skipped: list[RunResult] = []
        if src.type == "dbtable":
            from eyetable import dbconnect

            items = dbconnect.db_tables(src.config)
            wanted = keys_ if keys_ is not None else [i["key"] for i in items]
            for i in items:
                t = targets.table_for(src, i["name"])
                if i["key"] in wanted and t in hidden:
                    skipped.append(RunResult(0, i["key"], t, "skipped", 0, "hidden in Sources"))
            keys_ = [k for k in wanted if k not in {r.dataset_key for r in skipped}]
            if not keys_:
                return skipped
        elif targets.table_for(src) in hidden:
            return [RunResult(0, DATASET_KEY, targets.table_for(src), "skipped", 0, "hidden in Sources")]
        if src.type == "file" and src.config.get("pattern"):
            return [self._load_file_set(source, src.config)]
        if src.type == "file":
            history = [u for u, status in self.store.load_history(source) if status == "succeeded"]
            if not history:
                raise ValueError(f"no file has been loaded into {source!r} yet")
            start = max((i for i, u in enumerate(history) if u.mode == "replace"), default=0)
            results = []
            outer = getattr(_local, "progress", None)
            done = 0
            for i, upload in enumerate(history[start:]):
                # the files build one table, so progress counts across all of them
                inner = (lambda t, n, base=done: outer(t, base + n)) if outer else None
                with self.reporting(inner):
                    result = self.ingest_upload(
                        source, upload.filename, self.store.upload_content(upload.id),
                        mode="replace" if i == 0 else "append", keep_file=False,
                        whole=len(history[start:]) == 1,  # the first of several files isn't the whole table
                    )
                results.append(result)
                done += result.rows
                if result.status != "succeeded":
                    break
            return results
        if src.type == "gsheet":
            book = sheet_fetch(src.config["url"])
            wanted = src.config.get("tab_title")
            tab = next((t for t in book.tabs if t.title == wanted), None)
            if tab is None:
                raise ValueError(f'the tab "{wanted}" is no longer in "{book.title}"; it may have been renamed or deleted')
            if not tab.headers:
                raise ValueError(f'the tab "{wanted}" is empty now; nothing was reloaded')
            target = targets.table_for(src)
            if incremental:
                return [self._sheet_increment(book, tab, source, target)]
            return [self._load_sheet_tab(book, tab, source, target, "replace")]
        return skipped + self.ingest(source, keys=keys_, mode="auto" if incremental == "auto" else
                                     "incremental" if incremental else "replace")

    def _sheet_increment(self, book: gsheets.Workbook, tab: gsheets.Tab, source: str, table: str) -> RunResult:
        """Add the tab's rows past the incremental column (the whole tab is fetched; sheets can't be asked for less)."""
        try:
            p = incremental.plan(self.store, table)
        except incremental.ColumnGone as gone:
            return self._load_sheet_tab(book, tab, source, table, "replace", [_in_full(table, gone.column)])
        if p.since is None:
            return self._load_sheet_tab(book, tab, source, table, "replace")
        run_id = self.store.start_run(source, DATASET_KEY, table, "incremental")
        origin = f"{source} - {book.title} / {tab.title}"
        try:
            return self._write_increment(run_id, tab.title, table, origin, p,
                                         lambda split=None: incremental.newer([tab.records], p.column, p.since, p.inclusive))
        except incremental.ColumnGone:
            return self._load_sheet_tab(book, tab, source, table, "replace", [_in_full(table, p.column)])

    def _write_increment(self, run_id: int, key: str, table: str, origin: str, p: "incremental.Plan",
                         batches: Callable[..., Any], retry: tuple | None = None) -> RunResult:
        """Append an incremental load's rows; with a natural key, they replace their older copies."""
        def write(split):
            return self.store.write(table, self._counted(table, batches(split)), "append", run_id, origin=origin)

        note = None
        try:
            if retry:
                rows, note = self._write_or_split(*retry, write, undo=lambda: self.store.delete_run_rows(table, run_id))
            else:
                rows = write(None)
            # a history table merged the rows already (closing old versions); others drop their older copies
            replaced = self.store.replace_older(table, p.key, run_id) if p.key and rows and not self.store.has_history(table) else 0
        except Exception as exc:
            self.store.delete_run_rows(table, run_id)  # all or nothing, like a replace
            if retry and self._column_gone(retry, p.column):
                exc = incremental.ColumnGone(table, p.column)
            if isinstance(exc, incremental.ColumnGone):  # the caller loads it in full instead
                self.store.finish_run(run_id, "held", 0, None, [f"{p.column} is gone from the source; loaded in full instead."])
                raise exc from None
            failed = self._failed(run_id, table, exc)
            return RunResult(run_id, key, table, **failed, mode="incremental", since=p.since,
                             detail=traceback.format_exc())
        done = self._done(run_id, table, rows, note, full=False)
        if rows:
            self.scan_keys(table)
        return RunResult(run_id, key, table, "succeeded", mode="incremental", since=p.since, replaced=replaced, **done)

    def _column_gone(self, retry: tuple, column: str) -> bool:
        """After a database refused an incremental load: is it that the source no longer has the column?"""
        conn, source, key, dataset = retry
        if not getattr(conn, "reads_since", False) or not hasattr(conn, "metadata"):
            return False
        try:
            now = conn.metadata(key)
        except Exception:  # it's something else (the source can't be reached, say), which the load's own error tells
            return False
        if not now.columns or incremental.source_key([c.name for c in now.columns], column) is not None:
            return False
        self.store.save_dataset(source, now)
        return True

    # -- file sets: every file matching a pattern in a server folder (filesets.py) -------------

    def _load_file_set(self, source: str, config: dict[str, Any]) -> RunResult:
        """Load every file in the folder that matches the pattern into the source's one table (a replace).
        A column in any file becomes a column; rows from files without it are NULL. Each row's
        ET_source names its file."""
        table = targets.table_for(self.store.get_source(source))
        files = filesets.matching_files(config.get("folder", ""), config["pattern"], server_files=self.server_files)
        loadlog.step(f"{len(files):,} file{'s' if len(files) != 1 else ''} in {config.get('folder')} match {config['pattern']}")
        if not files:
            raise filesets.FileSetProblem(f"no file in {config.get('folder')} matches {config['pattern']}")
        run_id = self.store.start_run(source, DATASET_KEY, table, "replace")
        current = {"origin": source}
        columns: dict[str, str] = {}  # every column seen, in order, with its kind
        canon: dict[str, str] = {}  # a column's table name -> the heading first seen for it

        def batches():
            from eyetable.identifiers import column_name

            for f in files:
                try:
                    conn = FileConnector(self._resolve(config), content=f.read_bytes(), filename=f.name)
                    [dataset] = conn.discover()
                except Exception as exc:
                    raise ValueError(f"{f.name}: {exc}") from None
                for c in dataset.columns:
                    columns.setdefault(canon.setdefault(column_name(c.name), c.name), c.type)
                # the same heading in two files (even spelled Amount and amount) is one column
                rename = {c.name: canon[column_name(c.name)] for c in dataset.columns if canon[column_name(c.name)] != c.name}
                current["origin"] = f"{source} - {f.name}"
                loadlog.emit("file", f"{f}: {dataset.row_count:,} rows, {len(dataset.columns)} columns")
                for batch in conn.read(DATASET_KEY):
                    yield [{rename.get(k, k): v for k, v in r.items()} for r in batch] if rename else batch

        try:
            rows = self.store.write(table, self._counted(table, batches()), "replace", run_id,
                                    origin=lambda: current["origin"])
        except Exception as exc:
            failed = self._failed(run_id, table, exc)
            return RunResult(run_id, DATASET_KEY, table, **failed, detail=traceback.format_exc())
        done = self._done(run_id, table, rows, f"{len(files):,} file{'s' if len(files) != 1 else ''} matching {config['pattern']}",
                          full=True)
        self.store.save_catalog(source, [DatasetInfo(
            key=DATASET_KEY, name=DATASET_KEY, kind="file", columns=[ColumnInfo(n, k) for n, k in columns.items()],
            row_count=rows, detail={"folder": config.get("folder"), "pattern": config["pattern"],
                                    "files": [f.name for f in files]})])
        self.scan_keys(table)
        return RunResult(run_id, DATASET_KEY, table, "succeeded", **done)

    def update_file_source(self, name: str, folder: str | None, pattern: str | None, new_name: str | None,
                           test: bool = True) -> tuple[str, list[str]]:
        """Point a file source at the files matching `pattern` in `folder` on the server (an empty
        pattern goes back to uploaded files), and rename it if `new_name` differs. Returns
        (its name now, warnings). With `test`, nothing changes unless a matching file reads."""
        src = self.store.get_source(name)
        if src.type != "file":
            raise ValueError(f"{name} isn't a file source")
        config = dict(src.config)
        warnings: list[str] = []
        if pattern is not None:
            if pattern.strip():
                files = filesets.matching_files(folder or config.get("folder", ""), pattern, server_files=self.server_files)
                if test:
                    if not files:
                        raise filesets.FileSetProblem(f"no file in {folder or config.get('folder')} matches {pattern.strip()}")
                    first = files[0]
                    try:
                        FileConnector(self._resolve(config), content=first.read_bytes(), filename=first.name).discover()
                    except Exception as exc:
                        raise ValueError(f"{first.name} can't be read: {exc}") from None
                elif not files:
                    warnings.append("No file matches yet; the next load fails until one does.")
                config.update(folder=str(filesets.check_folder(folder or config.get("folder", ""), server_files=self.server_files)), pattern=pattern.strip())
            else:
                config.pop("pattern", None)
                config.pop("folder", None)
        elif folder is not None and config.get("pattern"):
            config["folder"] = str(filesets.check_folder(folder, server_files=self.server_files))
            if test and not filesets.matching_files(config["folder"], config["pattern"], server_files=self.server_files):
                raise filesets.FileSetProblem(f"no file in {config['folder']} matches {config['pattern']}")
        if config != src.config:
            self.store.save_source(name, "file", config)
        if new_name and new_name != name:
            self.rename_source(name, new_name)
            name = new_name
        return name, warnings

    # -- carrying on a load that failed partway (eyetable.resume) ----------------------------

    def _keep_for_resume(self, key: str, table: str, marks: "resuming.Marks", base_rows: int) -> dict[str, Any] | None:
        """After a failed full load: keep the staging table's complete pages for a retry and say
        where to carry on, or drop it (nothing complete to keep)."""
        if not marks.pages or not marks.state:
            self.store.drop_staging(table)
            return None
        held = self.store.trim_staging(table, base_rows + marks.kept_rows)
        if not held:
            self.store.drop_staging(table)
            return None
        where = resuming.describe(marks.state)
        loadlog.emit("warn", f"Kept the {held:,} rows of the complete pages in {table}__stg; a retry carries on from {where}")
        return {"key": key, "table": table, "state": marks.state, "rows": held, "pages": marks.pages, "where": where}

    def resume(self, source: str, info: dict[str, Any]) -> list[RunResult]:
        """Carry on a failed full load from where it stopped (`info`: a RunResult's resume): read the
        rest into the rows kept in the staging table, then swap the whole table in."""
        key, table = info["key"], info["table"]
        if not self.store.table_exists(f"{table}__stg"):
            raise ValueError(f"the rows kept from the failed load of {table} are gone (a full load may have run "
                             "since); run a full load instead")
        loadlog.step(f"Retrying the load of {table} from {info['where']}, after the {info['rows']:,} rows kept")
        run_id = self.store.start_run(source, key, table, "replace")
        outer = getattr(_local, "progress", None)
        with self.connector(source) as conn:
            try:
                # progress counts the kept rows too, so it reads as the whole table
                with self.reporting((lambda t, n: outer(t, info["rows"] + n)) if outer else None), resuming.capture() as marks:
                    added = self.store.write(table, self._counted(table, conn.read(key, resume=info["state"])), "replace", run_id,
                                             origin=f"{source} - {conn.origin(key)}", keep_on_failure=True, resume=True)
            except Exception as exc:
                detail = traceback.format_exc()
                kept = self._keep_for_resume(key, table, marks, info["rows"])
                if kept:  # the earlier pages are still there: the next retry carries on from the new mark
                    kept["pages"] += info.get("pages", 0)
                failed = self._failed(run_id, table, exc)
                return [RunResult(run_id, key, table, **failed, detail=detail, resume=kept)]
        rows = info["rows"] + added
        done = self._done(run_id, table, rows, f"retried from {info['where']}: {info['rows']:,} rows kept + {added:,} new",
                          full=True, whole=False)
        self.scan_keys(table)
        return [RunResult(run_id, key, table, "succeeded", **done)]

    # -- finishing a load: what it did, and what changed since the last one (drift.py) -----------

    def _failed(self, run_id: int, table: str, exc: Exception) -> dict[str, Any]:
        """Record a load that didn't work, as the RunResult's status, rows, error and so on. One that was
        held back on purpose (drift.Held) is a warning with what to do, not an error."""
        self.store.take_load_facts(), self.store.take_load_warnings(), self.store.take_merge_stats()
        if not isinstance(exc, drift.Held):
            error = f"{type(exc).__name__}: {exc}"
            self.store.finish_run(run_id, "failed", 0, error)
            return {"status": "failed", "rows": 0, "error": error}
        text = exc.text
        try:  # say so if the missing column seems to have a new name
            watch, known = getattr(_local, "watch", None), self.store.get_shape(table)
            if watch and known and known["normal"]:
                now, was = watch.shape({}), known["normal"]
                gone, new = [c for c in was["columns"] if c not in now["columns"]], [c for c in now["columns"] if c not in was["columns"]]
                for old, name in drift._renamed(gone, new, was["columns"], now["columns"]).items():
                    text += f" {old} looks like it was renamed to {name} at the source."
        except Exception:
            log.exception("couldn't compare the columns of %s", table)
        w = drift.warning("held", text, exc.todo)
        loadlog.emit("warn", drift.said(w))
        known = self.store.get_shape(table) or {}
        self._keep_warnings(table, known.get("warnings"), [w])
        self.store.finish_run(run_id, "held", 0, None, [drift.said(w)])
        return {"status": "held", "rows": 0, "warnings": [drift.said(w)], "note": "warning: " + drift.said(w)}

    def _keep_warnings(self, table: str, before: list[dict[str, str]] | None, now: list[dict[str, str]], **shapes: Any) -> None:
        """A schema change stays on the table until someone has seen it; the rest is about the last load only."""
        seen = [w for w in before or [] if w["kind"] == "schema" and w["text"] not in {n["text"] for n in now}]
        self.store.save_shape(table, warnings=(seen + now)[-MAX_WARNINGS:] or None, changed_at=dt.datetime.now(dt.timezone.utc), **shapes)

    def _done(self, run_id: int, table: str, rows: int, note: str | None = None, *, full: bool, whole: bool = True,
              extra: list[dict[str, str]] | None = None) -> dict[str, Any]:
        """Record a load that worked: its note, and warnings about anything that changed since the load
        before. `full`: it brought the whole table. `whole=False`: only part of it was watched (a retry)."""
        facts, found = self.store.take_load_facts(), list(extra or [])
        try:
            watch, known = getattr(_local, "watch", None), self.store.get_shape(table) or {}
            shapes: dict[str, Any] = {}
            if watch and whole:
                now, was = watch.shape(facts["kinds"]), known.get("normal")
                odd: list[dict[str, str]] = []
                if was:
                    saved = self.store.get_table_key(table)
                    changed = drift.compare_columns(table, was, now, full=full, kept=not full or facts["views"] is not None,
                                                    views=facts["views"], key=saved and saved.get("key"),
                                                    increment=self.store.get_increment(table))
                    if any("incremental column" in w["todo"] for w in changed):
                        found = []  # that says it already
                    found += changed
                    odd = drift.compare_values(table, was, now, full=full, not_deleted=facts["not_deleted"])
                    found += odd
                shapes = {"normal": drift.next_normal(was, now, full, bool(odd)), "latest": drift.next_normal(was, now, full, False)}
            if shapes or found:
                self._keep_warnings(table, known.get("warnings"), found, **shapes)
        except Exception:  # a check never stops a load
            log.exception("couldn't compare this load of %s with the ones before", table)
        for w in found:
            loadlog.emit("warn", drift.said(w))
        texts = [drift.said(w) for w in found] + self.store.take_load_warnings()
        self.store.finish_run(run_id, "succeeded", rows, warnings=texts)
        return {"rows": rows, "note": self._merge_note(note, texts), "warnings": texts}

    def expect(self, table: str) -> None:
        """What the last load looked like is how this table is from now on; its warnings are dealt with."""
        known = self.store.get_shape(table)
        if known:
            self.store.save_shape(table, normal=known["latest"] or known["normal"], warnings=None)

    def _merge_note(self, note: str | None, warnings: list[str]) -> str | None:
        """Add what the last history merge on this thread did to a load's note, and its warnings."""
        stats = self.store.take_merge_stats()
        parts = [note] if note else []
        if stats:
            parts.append(f"history: {stats['new']:,} new, {stats['changed']:,} changed, {stats['unchanged']:,} unchanged"
                         + (f", {stats['deleted']:,} deleted in the source" if stats["deleted"] else "")
                         + (f", {stats['returned']:,} back in the source" if stats["returned"] else ""))
        parts += ["warning: " + w for w in warnings]
        return "; ".join(parts) or None

    def _table_of(self, source: str, name: str = DATASET_KEY) -> str:
        """The table a source's dataset loads into (named after the source if there's no source yet)."""
        try:
            return targets.table_for(self.store.get_source(source), name)
        except SourceNotFound:
            return table_name(source, name)

    def rename_source(self, old: str, new: str) -> None:
        """Rename a source; tables named after it follow (their old copies archived). See rename."""
        self.rename(old, new_name=new)

    def rename(self, source: str, new_name: str | None = None, table: str | None = None,
               new_table: str | None = None) -> dict[str, Any]:
        """Rename a source and/or one of its tables (`table`, given a new name `new_table`, which may
        name a schema: "finance.ledger").

        A table that changes name isn't renamed in place: the old table is archived (kept, as
        <schema>_archived.<table>_<yyyymmdd_hhmmss>), its settings (natural key, incremental
        column, hidden) move to the new name, and the next full load creates the new table.
        Tables still named after the source (<source>__x) follow a new source name the same way;
        a table with a name of its own keeps it. Returns what changed.
        """
        src = self.store.get_source(source)
        new_name = (new_name or source).strip()
        if new_name != source:
            if not SOURCE_NAME.match(new_name):
                raise ValueError("source names are lowercase letters, digits and _, starting with a letter")
            if self.store.source_exists(new_name):
                raise ValueError(f"there is already a source named {new_name}")
        current = targets.entries(src)
        chosen = None
        if new_table is not None:
            matches = [e for e in current if e["ref"] == table] if table else current[:1] if len(current) == 1 else []
            if not matches:
                raise ValueError(f"{source} has no table {table}" if table else f"say which of {source}'s tables to rename")
            chosen = matches[0]
            schema, name = targets.parse(new_table, self.store.data_schema, self.store.meta_schema)
            wanted = self.store.ref(schema, name)
        plan = []
        for e in current:
            default = table_name(new_name, e["name"])
            if chosen is not None and e is chosen:
                want = wanted
            elif e["target"]:
                want = e["target"]
            else:
                want = default
            plan.append((e, want, None if want == default else want))
        wants = [w for _, w, _ in plan]
        if len(set(wants)) != len(wants):
            raise ValueError("two of its tables would have the same name")
        for e, want, _ in plan:
            if want != e["ref"]:
                taken = [s.name for s in self.store.list_sources() if s.name != source and want in targets.tables(s)]
                if taken:
                    raise ValueError(f"{want} is already the table of {taken[0]}")
                if self.store.table_exists(want):
                    raise ValueError(f"a table named {want} already exists; choose another name")
        changes = []
        for e, want, _ in plan:
            if want == e["ref"]:
                continue
            archived = self.store.archive_table(e["ref"])
            self.store.move_table_settings(e["ref"], want)
            self.store.ensure_schema(self.store.split(want)[0])
            loadlog.step(f"{e['ref']} becomes {want}" + (f"; the old table is kept as {archived}" if archived else ""))
            changes.append({"key": e["key"], "from": e["ref"], "to": want, "archived_as": archived})
        config = dict(src.config)
        if src.type == "dbtable":
            from eyetable import dbconnect

            items = [dict(i) for i in dbconnect.db_tables(config)]
            for item, (_, _, target) in zip(items, plan):
                if target:
                    item["target"] = target
                else:
                    item.pop("target", None)
            config.update(tables=items, schema=items[0]["schema"], table=items[0]["table"], kind=items[0]["kind"])
        else:
            target = plan[0][2]
            if target:
                config["target"] = target
            else:
                config.pop("target", None)
        if config != src.config:
            self.store.save_source(source, src.type, config)
        if new_name != source:
            self.store.rename_source(source, new_name)
        return {"source": new_name, "renamed_from": source if new_name != source else None, "tables": changes}

    # -- big tables: reading in parts -----------------------------------------------------

    def _write_or_split(self, conn: Connector, source: str, key: str, dataset: DatasetInfo,
                        write: Callable[[str | None], int], undo: Callable[[], None] | None = None) -> tuple[int, str | None]:
        """Write a dataset; if reading it in one query times out, read it in parts instead.

        `write(split)` loads it (split: the column to read it in parts by, or None). A table
        that times out in one query is switched to parts by its best column (a creation time,
        say) and keeps loading that way. Returns (rows, a note on how it was read).
        """
        from eyetable.connectors.dbtable import is_timeout, split_candidates

        parts_by = None
        if getattr(conn, "reads_in_parts", False):
            parts_by = (conn._item(key).get("split") or {}).get("column")
        try:
            rows = write(None)
        except Exception as exc:
            if parts_by or not getattr(conn, "reads_in_parts", False) or not is_timeout(exc):
                raise
            choices = split_candidates(dataset.columns) or conn.split_columns(key)
            if not choices:
                raise
            if undo:
                undo()
            column = choices[0]
            loadlog.emit("warn", f"Reading it in one query timed out ({exc}); reading it again in parts by {column}")
            log.warning("%s/%s timed out in one query; reading it in parts by %s", source, key, column)
            rows = write(column)
            self.set_split(source, key, column, auto=True)
            return rows, (f"reading it in one query timed out, so it was read in {conn.parts_read.get(key, 0):,} parts "
                          f"by {column}; it loads in parts from now on")
        if parts_by:
            return rows, f"read in {conn.parts_read.get(key, 0):,} parts by {parts_by}"
        return rows, None

    def set_split(self, source: str, key: str, column: str | None, auto: bool = False) -> None:
        """Read a database source's table in parts by `column` from now on (None: in one query)."""
        from eyetable import dbconnect

        src = self.store.get_source(source)
        if src.type != "dbtable":
            raise ValueError(f"{source} isn't a database source")
        items = [dict(i) for i in dbconnect.db_tables(src.config)]
        found = [i for i in items if i["key"] == key]
        if not found:
            raise ValueError(f"{source} has no table {key}")
        if column:
            found[0]["split"] = {"column": column, "auto": auto}
        else:
            found[0].pop("split", None)
        config = {**src.config, "tables": items, "schema": items[0]["schema"], "table": items[0]["table"],
                  "kind": items[0]["kind"]}
        self.store.save_source(source, "dbtable", config)

    def discover(self, source: str) -> list[DatasetInfo]:
        """Walk the source's metadata, record every dataset found in the catalog."""
        with self.connector(source) as conn:
            datasets = conn.discover()
        self.store.save_catalog(source, datasets)
        return datasets

    def ingest(
        self,
        source: str,
        keys: list[str] | None = None,
        mode: str = "replace",
        batch_size: int = 1000,
    ) -> list[RunResult]:
        """Pull datasets from a source into core storage, one run per dataset.

        With no `keys`, every readable dataset in the catalog is ingested
        (discovering first if the source has never been discovered).
        """
        src = self.store.get_source(source)
        catalog = {d.key: d for _, d in self.store.list_datasets(source)}
        if not catalog:
            catalog = {d.key: d for d in self.discover(source)}
        if keys is None:
            keys = [k for k, d in catalog.items() if d.readable]
        unknown = [k for k in keys if k not in catalog]
        if unknown:
            raise UnknownDataset(f"not in {source!r} catalog (run discover?): {', '.join(unknown)}")
        # an API source whose statement set has an incremental window loads incrementally by it
        window = targets.statement_window(src)
        if mode == "incremental":
            chosen = self.store.increments()
            keys = [k for k in keys if window or targets.table_for(src, catalog[k].name) in chosen]
            if not keys:
                raise incremental_problem("no incremental column is chosen for this table; choose one in Preview Data")

        chosen_columns = self.store.increments() if mode == "auto" else {}
        results = []
        with self.connector(source) as conn:
            for key in keys:
                table = targets.table_for(src, catalog[key].name)
                # "auto": this table incrementally if it has an incremental column, else in full
                key_mode = ("incremental" if table in chosen_columns or window else "replace") if mode == "auto" else mode
                full_note, extra = None, []
                if key_mode == "incremental" and window:
                    if self._has_statement_column(table):
                        results.append(self._ingest_statements(conn, source, key, table, window, batch_size))
                        continue
                    # rows loaded before they were tagged with their statement can't be told apart
                    full_note = (f"the table had no {STATEMENT_COLUMN} column yet to tell its statements apart, so this "
                                 "load ran in full; incremental loads replace just their statements from now on")
                    loadlog.step(f"{table}: {full_note}")
                elif key_mode == "incremental":
                    try:
                        p = incremental.plan(self.store, table)
                        loadlog.step(f"{table}: incremental by {p.column}; " + (
                            f"rows with {p.column} {'>=' if p.inclusive else '>'} {p.since}"
                            + (f", replacing older copies by the natural key {' + '.join(p.key)}" if p.key else ", appended (no natural key)")
                            if p.since is not None else "the table is empty, so it loads in full"))
                        if p.since is not None:
                            results.append(self._ingest_increment(conn, source, key, catalog[key], table, p, batch_size))
                            continue
                    except incremental.ColumnGone:
                        extra = [_in_full(table, self.store.get_increment(table))]
                    # an empty (or missing) table: there is nothing to go on, so load it all
                run_id = self.store.start_run(source, key, table, "replace" if key_mode == "incremental" else key_mode)
                write_mode = "replace" if key_mode == "incremental" else key_mode

                # an API source's full load keeps its complete pages if it fails, for a retry
                keep = (write_mode == "replace" and getattr(conn, "resumable", False)
                        and not self.store.has_history(table))

                def write(split, key=key, table=table, run_id=run_id, write_mode=write_mode, keep=keep):
                    loadlog.step(f"Reading {conn.origin(key)} into {table}" + (f" in parts by {split}" if split else ""))
                    read = conn.read(key, batch_size, split=split) if split else conn.read(key, batch_size)
                    return self.store.write(table, self._counted(table, read), write_mode, run_id,
                                            origin=f"{source} - {conn.origin(key)}", keep_on_failure=keep)

                try:
                    with resuming.capture() as marks:
                        rows, note = self._write_or_split(conn, source, key, catalog[key], write)
                except Exception as exc:
                    detail = traceback.format_exc()
                    if isinstance(exc, drift.Held):
                        results.append(RunResult(run_id, key, table, **self._failed(run_id, table, exc), detail=detail))
                        continue
                    kept = self._keep_for_resume(key, table, marks, 0) if keep else None
                    error = f"{type(exc).__name__}: {exc}"
                    self.store.finish_run(run_id, "failed", 0, error + (f" ({kept['rows']:,} rows kept; a retry carries on "
                                                                        f"from {kept['where']})" if kept else ""))
                    results.append(RunResult(run_id, key, table, "failed", 0, error, detail=detail, resume=kept))
                else:
                    note = "; ".join(n for n in (full_note, note) if n) or None
                    done = self._done(run_id, table, rows, note, full=write_mode == "replace", extra=extra)
                    results.append(RunResult(run_id, key, table, "succeeded", **done))
                    self.scan_keys(table)
        return results

    def _has_statement_column(self, table: str) -> bool:
        return (self.store.table_exists(table) and not self.store.sampled(table)
                and STATEMENT_COLUMN in {c["name"] for c in self.store.columns(table)})

    # -- samples: the first rows of one table, to set it up before its first full load ---------

    def sample_table(self, source: str, table: str | None = None, rows: int = SAMPLE_ROWS,
                     sheet_fetch: Callable[[str], gsheets.Workbook] = gsheets.fetch_workbook) -> RunResult:
        """Refresh one table's metadata (its columns, and row count where the source says) and load
        just its first `rows` rows, so its natural key and incremental column can be chosen before
        its first full load. The table is marked as a sample: the next real load (Reload,
        Incremental, a group or schedule) replaces it with a full load, whatever its settings."""
        src = self.store.get_source(source)
        if src.type == "file":
            raise ValueError("a file source holds the whole file it was loaded from; there's nothing to sample")
        if src.type == "gsheet":
            target = targets.table_for(src)
            if table and table != target:
                raise ValueError(f"{source} has no table {table}")
            book = sheet_fetch(src.config["url"])
            tab = next((t for t in book.tabs if t.title == src.config.get("tab_title")), None)
            if tab is None:
                raise ValueError(f'the tab "{src.config.get("tab_title")}" is no longer in "{book.title}"')
            run_id = self.store.start_run(source, DATASET_KEY, target, "sample")
            return self._write_sample(run_id, source, DATASET_KEY, target, tab.records[:rows],
                                      f"{book.title} / {tab.title}", total=len(tab.records))
        if src.type == "dbtable":
            entries = targets.entries(src)
            picked = [e for e in entries if e["ref"] == table] if table else entries[:1]
            if not picked:
                raise ValueError(f"{source} has no table {table}")
            key, target = picked[0]["key"], picked[0]["ref"]
        else:
            catalog = {d.key: d for _, d in self.store.list_datasets(source)} or {d.key: d for d in self.discover(source)}
            pairs = [(k, targets.table_for(src, d.name)) for k, d in catalog.items() if d.readable]
            picked = [p for p in pairs if p[1] == table] if table else pairs[:1]
            if not picked:
                raise ValueError(f"{source} has no table {table}")
            key, target = picked[0]
        loadlog.step(f"Sampling {target}: its metadata and first {rows} rows")
        run_id = self.store.start_run(source, key, target, "sample")
        total = None
        try:
            with self.connector(source) as conn:
                if hasattr(conn, "metadata"):  # refresh this table's catalog entry: columns, row count
                    info = conn.metadata(key)
                    self.store.save_dataset(source, info)
                    total = info.row_count
                records = conn.sample(key, rows)
                origin = conn.origin(key)
        except Exception as exc:
            failed = self._failed(run_id, target, exc)
            return RunResult(run_id, key, target, **failed, mode="sample", detail=traceback.format_exc())
        return self._write_sample(run_id, source, key, target, records, origin, total)

    def _write_sample(self, run_id: int, source: str, key: str, table: str, records: list[dict], origin: str,
                      total: int | None) -> RunResult:
        try:
            rows = self.store.write(table, [records] if records else [], "replace", run_id,
                                    origin=f"{source} - {origin} (sample)", sample=True)
        except Exception as exc:
            failed = self._failed(run_id, table, exc)
            return RunResult(run_id, key, table, **failed, mode="sample", detail=traceback.format_exc())
        self.store.finish_run(run_id, "succeeded", rows)
        self._scan_quietly(table)  # now, so its key and incremental candidates show straight away
        of = f" of about {total:,}" if total else ""
        return RunResult(run_id, key, table, "succeeded", rows, mode="sample",
                         note=f"sample: the first {rows:,} rows{of}; its next load replaces them with the whole table")

    def _ingest_statements(self, conn: Connector, source: str, key: str, table: str, window: dict[str, Any],
                           batch_size: int) -> RunResult:
        """An incremental load of a statement set: run just its incremental window (today-4 to today,
        say) and, once every statement is in, replace the rows of those statements (by ET_statement)
        with the new ones, in one transaction. No natural key is needed; a failure changes nothing."""
        labels = [s.label for s in expand_statements(window)]
        span = labels[0] if len(labels) == 1 else f"{labels[0]} to {labels[-1]}"
        loadlog.step(f"{table}: incremental by its statement set: {len(labels):,} statement"
                     f"{'s' if len(labels) != 1 else ''} ({span}), replacing their rows by {STATEMENT_COLUMN}")
        run_id = self.store.start_run(source, key, table, "incremental")
        origin = f"{source} - {conn.origin(key)}"
        conn.window, conn.ran = True, []
        try:
            read = self._counted(table, conn.read(key, batch_size))
            if self.store.has_history(table):  # a history table merges by its natural key; nothing is deleted
                rows, deleted = self.store.write(table, read, "append", run_id, origin=origin), 0
            else:
                rows, deleted = self.store.replace_statements(table, read, run_id, origin, lambda: list(conn.ran))
        except Exception as exc:
            detail = traceback.format_exc()
            failed = self._failed(run_id, table, exc)
            return RunResult(run_id, key, table, **failed, mode="incremental", since=labels[0], detail=detail)
        finally:
            conn.window = False
        ran = len(conn.ran)
        note = (f"ran {ran:,} statement{'s' if ran != 1 else ''} ({span})"
                + ("" if self.store.has_history(table) else f": their {deleted:,} old rows were replaced"))
        done = self._done(run_id, table, rows, note, full=False)
        if rows:
            self.scan_keys(table)
        return RunResult(run_id, key, table, "succeeded", mode="incremental", since=labels[0], **done)

    def _ingest_increment(self, conn: Connector, source: str, key: str, dataset: DatasetInfo, table: str,
                          p: "incremental.Plan", batch_size: int) -> RunResult:
        run_id = self.store.start_run(source, key, table, "incremental")
        origin = f"{source} - {conn.origin(key)}"
        column = incremental.source_key([c.name for c in dataset.columns], p.column) \
            if getattr(conn, "reads_since", False) else None

        def batches(split=None):
            if column is not None:  # the database is asked for just the newer rows
                more = {"split": split} if split else {}
                return conn.read(key, batch_size, since=(column, p.since, p.inclusive), **more)
            return incremental.newer(conn.read(key, batch_size), p.column, p.since, p.inclusive)

        return self._write_increment(run_id, key, table, origin, p, batches, retry=(conn, source, key, dataset))


def _in_full(table: str, column: str) -> dict[str, str]:
    return drift.warning("schema", f"{column}, which incremental loads of {table} went by, is gone from the source, so it was loaded in full.",
                         "Choose another incremental column in Preview Data; until then every load is a full one.")


def incremental_problem(message: str) -> Exception:
    return incremental.IncrementalProblem(message)
