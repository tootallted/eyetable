"""Command line interface: `eyetable --help`."""

import json
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.table import Table

from eyetable.config import load_settings
from eyetable.connectors.postman import import_postman, parse_pagination_option
from eyetable.credentials import KEY_SETTING, OLD_KEY_SETTING, env_ref, env_refs, key_ring, own_setting
from eyetable.engine import Engine
from eyetable.store import CoreStore

app = typer.Typer(help="Capture data from any source into storage you own.", no_args_is_help=True)
source_app = typer.Typer(help="Register and manage data sources.", no_args_is_help=True)
app.add_typer(source_app, name="source")
users_app = typer.Typer(help="Who may sign in to the source management page, and their role.", no_args_is_help=True)
app.add_typer(users_app, name="users")
secrets_app = typer.Typer(help="The key stored secrets are encrypted with, and the settings sources may use.",
                          no_args_is_help=True)
app.add_typer(secrets_app, name="secrets")
console = Console()


def _engine() -> Engine:
    s = load_settings()
    return Engine(CoreStore(s.database_url, s.meta_schema, s.data_schema))


def _fail(message: str) -> None:
    console.print(f"[red]error:[/red] {message}")
    raise typer.Exit(1)


def _usable(config: dict) -> list[str]:
    """The settings a command typed on the server names, to approve for sources (never eyetable's own)."""
    return [n for n in env_refs(config) if not own_setting(n)]


def _pairs(items: list[str] | None, what: str) -> dict[str, str]:
    out = {}
    for item in items or []:
        key, sep, value = item.partition("=")
        if not sep:
            _fail(f"{what} must look like KEY=VALUE, got {item!r}")
        out[key] = value
    return out


@app.command()
def init() -> None:
    """Create the core storage schemas and metadata tables."""
    s = load_settings()
    CoreStore(s.database_url, s.meta_schema, s.data_schema).init()
    console.print(f"core storage ready at [bold]{s.database_url.split('@')[-1]}[/bold]")


@source_app.command("add-db")
def add_db(
    name: str,
    url: Annotated[Optional[str], typer.Option(help="Full SQLAlchemy URL; may contain ${VAR} references.")] = None,
    driver: Annotated[Optional[str], typer.Option(help="e.g. postgresql+psycopg, mssql+pyodbc, mysql+pymysql")] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    database: Optional[str] = None,
    username: Optional[str] = None,
    password_env: Annotated[Optional[str], typer.Option(help="Env var holding the password (recommended).")] = None,
    ask_password: Annotated[bool, typer.Option(help="Prompt for a password and store it in core storage.")] = False,
    schema: Annotated[Optional[list[str]], typer.Option(help="Only discover these schemas (repeatable).")] = None,
    query: Annotated[Optional[list[str]], typer.Option(help="Driver URL params KEY=VALUE (repeatable).")] = None,
    replace: bool = False,
) -> None:
    """Register a database source, with credentials, and verify the connection."""
    if not url and not driver:
        _fail("pass --url or --driver")
    config: dict = {"url": url} if url else {
        "driver": driver, "host": host, "port": port, "database": database, "username": username,
        "query": _pairs(query, "--query"),
    }
    if password_env:
        config["password"] = env_ref(password_env)
    elif ask_password:
        config["password"] = typer.prompt("password", hide_input=True)
        console.print("[yellow]note:[/yellow] password stored in core storage; --password-env keeps it out")
    if schema:
        config["schemas"] = schema
    try:
        _engine().add_source(name, "database", config, replace=replace, approve_env=_usable(config))
    except Exception as exc:
        _fail(str(exc))
    console.print(f"connected and registered database source [bold]{name}[/bold]")


@source_app.command("add-postman")
def add_postman(
    name: str,
    collection: Annotated[Path, typer.Argument(help="Exported Postman collection (.json).", exists=True)],
    environment: Annotated[Optional[Path], typer.Option(help="Exported Postman environment (.json).", exists=True)] = None,
    var: Annotated[Optional[list[str]], typer.Option(help="Variable override KEY=VALUE (repeatable).")] = None,
    records_path: Annotated[Optional[list[str]], typer.Option(help="'Request key=dotted.path' to the rows (repeatable).")] = None,
    allow_method: Annotated[Optional[list[str]], typer.Option(help="Also ingest requests with this method, e.g. POST.")] = None,
    paginate: Annotated[Optional[list[str]], typer.Option(
        help="'Request key=type[,option=value,...]' with type page, offset, cursor or next_link, "
             "e.g. 'Users/List users=page,size_param=per_page,size=100' (repeatable).")] = None,
    replace: bool = False,
) -> None:
    """Register an API source from a Postman collection export."""
    env_data = json.loads(environment.read_text(encoding="utf-8")) if environment else None
    config, secrets = import_postman(
        name, json.loads(collection.read_text(encoding="utf-8")), env_data, _pairs(var, "--var")
    )
    if records_path:
        config["records_path"] = _pairs(records_path, "--records-path")
    if allow_method:
        config["allow_methods"] = [m.upper() for m in allow_method]
    if paginate:
        config["pagination"] = {}
        for item in paginate:
            try:
                key, settings = parse_pagination_option(item)
            except ValueError as exc:
                _fail(f"--paginate {item!r}: {exc}")
            config["pagination"][key] = settings
    try:
        _engine().add_source(name, "postman", config, replace=replace,
                             approve_env=[*_usable({"names": [env_ref(n) for n in secrets]}),
                                          *_usable(config["variables"])])
    except Exception as exc:
        if secrets:
            console.print("set these before registering: " + ", ".join(secrets))
        _fail(str(exc))
    console.print(f"registered Postman source [bold]{name}[/bold]")
    if secrets:
        console.print("secret environment values were not stored; keep these set: " + ", ".join(secrets))


@source_app.command("list")
def list_sources() -> None:
    """Show registered sources."""
    table = Table("name", "type", "updated")
    for s in _engine().store.list_sources():
        table.add_row(s.name, s.type, f"{s.updated_at:%Y-%m-%d %H:%M}")
    console.print(table)


@source_app.command("test")
def test_source(name: str) -> None:
    """Check a source can be reached with its stored config."""
    try:
        with _engine().connector(name) as conn:
            conn.test()
    except Exception as exc:
        _fail(str(exc))
    console.print(f"[green]ok[/green] {name}")


@source_app.command("remove")
def remove_source(name: str) -> None:
    """Forget a source and its catalog (ingested tables are kept)."""
    try:
        _engine().store.remove_source(name)
    except Exception as exc:
        _fail(str(exc))
    console.print(f"removed {name}")


def _dataset_table(rows) -> Table:
    table = Table("source", "dataset", "kind", "columns x rows", "note")
    for source, d in rows:
        note = d.detail.get("probe_error") or ("" if d.readable else f"{d.detail.get('method')} not ingested")
        table.add_row(source, d.key, d.kind, d.shape, note)
    return table


@app.command()
def discover(source: str) -> None:
    """Walk a source's metadata and catalog every dataset it exposes."""
    try:
        datasets = _engine().discover(source)
    except Exception as exc:
        _fail(str(exc))
    console.print(_dataset_table((source, d) for d in datasets))
    console.print(f"{len(datasets)} dataset(s) cataloged")


@app.command()
def datasets(source: Annotated[Optional[str], typer.Argument()] = None) -> None:
    """Show the dataset catalog."""
    console.print(_dataset_table(_engine().store.list_datasets(source)))


@app.command()
def ingest(
    source: str,
    dataset: Annotated[Optional[list[str]], typer.Option(help="Dataset key (repeatable); default all.")] = None,
    mode: Annotated[str, typer.Option(help="replace or append")] = "replace",
    batch_size: int = 1000,
) -> None:
    """Pull datasets from a source into core storage."""
    try:
        results = _engine().ingest(source, dataset, mode, batch_size)
    except Exception as exc:
        _fail(str(exc))
    table = Table("dataset", "table", "status", "rows", "error")
    for r in results:
        color = "green" if r.status == "succeeded" else "red"
        table.add_row(r.dataset_key, r.table, f"[{color}]{r.status}[/{color}]", str(r.rows), r.error or "")
    console.print(table)
    if any(r.status == "failed" for r in results):
        raise typer.Exit(1)


@app.command()
def runs(source: Annotated[Optional[str], typer.Argument()] = None, limit: int = 20) -> None:
    """Show recent ingestion runs."""
    table = Table("id", "source", "dataset", "status", "rows", "started", "error")
    for r in _engine().store.list_runs(source, limit):
        table.add_row(str(r.id), r.source, r.dataset_key, r.status, str(r.rows_written),
                      f"{r.started_at:%Y-%m-%d %H:%M:%S}", r.error or "")
    console.print(table)


@app.command()
def upload(
    source: str,
    file: Annotated[Path, typer.Argument(help="CSV file to load.", exists=True, dir_okay=False)],
    mode: Annotated[str, typer.Option(help="replace or append, for an existing file source")] = "replace",
    create: Annotated[bool, typer.Option(help="Register SOURCE as a new file source first.")] = False,
) -> None:
    """Load a CSV file into a file source (same as dropping it on the web page)."""
    try:
        result = _engine().ingest_upload(source, file.name, file.read_bytes(), mode=mode, create=create)
    except Exception as exc:
        _fail(str(exc))
    if result.status != "succeeded":
        _fail(result.error or "ingestion failed")
    console.print(f"{result.rows} row(s) from {file.name} -> [bold]{result.table}[/bold] ({mode})")


@app.command()
def serve(
    host: Annotated[str, typer.Option(help="Interface to listen on.")] = "127.0.0.1",
    port: int = 8765,
) -> None:
    """Run the web API and the source management page.

    Needs EYETABLE_API_TOKEN (any long random string); the page asks for it.
    EYETABLE_CORS_ORIGINS (comma-separated) lists the sites allowed to call the
    API; default https://tootallted.github.io.
    """
    import os

    import uvicorn

    from eyetable.api import DEFAULT_CORS_ORIGINS, DEFAULT_MAX_UPLOAD_BYTES, create_app
    from eyetable.google_auth import GoogleConnection
    from eyetable.query import QueryRunner
    from eyetable.signin import DEFAULT_GOOGLE_CLIENT_ID, SignIn

    s = load_settings()
    token = os.environ.get("EYETABLE_API_TOKEN", "")
    if len(token) < 16:
        _fail(
            "set EYETABLE_API_TOKEN to a random string of 16+ characters (in .env or the shell), e.g.\n"
            "  python -c \"import secrets; print(secrets.token_urlsafe(32))\""
        )
    origins = [o.strip() for o in os.environ.get("EYETABLE_CORS_ORIGINS", "").split(",") if o.strip()]
    max_mb = os.environ.get("EYETABLE_MAX_UPLOAD_MB")
    store = CoreStore(s.database_url, s.meta_schema, s.data_schema)
    store.init()
    from eyetable import vault

    vault.note_served(store, key_ring())
    for source, names in vault.refused_env(store).items():
        console.print(f"[yellow]note:[/yellow] source {source} can't load: it uses {', '.join(names)}, which sources may not "
                      "(see eyetable secrets status)")
    from eyetable.keys import keep_history_for_keyed

    turned_on, left = keep_history_for_keyed(store)  # every table with a natural key keeps history
    if turned_on:
        console.print(f"history: now kept for {', '.join(turned_on)} (from each table's next load)")
    if left:
        console.print(f"[yellow]note:[/yellow] history not kept for {', '.join(left)}: its natural key no longer "
                      "holds (blank or repeated values); fix the data or choose another key")
    views = store.refresh_current_views()  # <table>_current beside every table: its current rows
    console.print(f"views: {len(views)} <table>_current view{'s' if len(views) != 1 else ''} of current rows")
    query_url = os.environ.get("EYETABLE_QUERY_DATABASE_URL") or None
    if query_url is None and store.db.dialect.name == "postgresql":
        console.print(
            "[yellow]note:[/yellow] EYETABLE_QUERY_DATABASE_URL is not set, so the query window runs as the main "
            "database role (still read-only); scripts/setup-postgres.ps1 creates a SELECT-only role for it"
        )
    limited_url = os.environ.get("EYETABLE_LIMITED_DATABASE_URL") or None
    runner = QueryRunner(store, query_url, float(os.environ.get("EYETABLE_QUERY_TIMEOUT_S", "30")), limited_url)
    if limited_url is None and store.db.dialect.name == "postgresql":
        console.print("[yellow]note:[/yellow] EYETABLE_LIMITED_DATABASE_URL is not set, so people who may see only some "
                      "tables can't run queries (see the README)")
    author = None
    author_url = os.environ.get("EYETABLE_AUTHOR_DATABASE_URL")
    if author_url:  # saving views and procedures from the query window (authoring.py)
        from eyetable.authoring import Author, AuthorError

        try:
            author = Author(store, author_url, os.environ.get("EYETABLE_VIEWS_SCHEMA") or "eyetable_views",
                            reader=runner.reader)
            author.setup()
            runner.views_schema = author.schema if not author.problem else None
            if runner.limited and not author.problem:
                runner.limited.author = author
            console.print(f"views: saving to {author.schema}" if not author.problem
                          else f"[yellow]note:[/yellow] {author.problem}")
        except AuthorError as exc:
            console.print(f"[yellow]note:[/yellow] {exc}")
            author = None
    app_ = create_app(
        Engine(store, scan_keys="background"),  # key scans after loads don't hold up the page
        token,
        cors_origins=origins or DEFAULT_CORS_ORIGINS,
        max_upload_bytes=int(max_mb) * 1024 * 1024 if max_mb else DEFAULT_MAX_UPLOAD_BYTES,
        query_runner=runner,
        author=author,
        hook_key=os.environ.get("EYETABLE_HOOK_KEY") or None,
        signin=SignIn(
            token,
            allowed=os.environ.get("EYETABLE_ALLOWED_USERS"),
            google_client_id=os.environ.get("EYETABLE_GOOGLE_SIGNIN_CLIENT_ID") or DEFAULT_GOOGLE_CLIENT_ID,
            ms_client_id=os.environ.get("EYETABLE_MS_CLIENT_ID"),
            ms_tenant_id=os.environ.get("EYETABLE_MS_TENANT_ID"),
            session_hours=float(os.environ.get("EYETABLE_SESSION_HOURS", "12")),
        ),
        google=GoogleConnection(
            store,
            os.environ.get("GOOGLE_CLIENT_ID"),
            os.environ.get("GOOGLE_CLIENT_SECRET"),
            key_ring(),
        ),
    )
    console.print(f"source management: [bold]http://{host}:{port}/source_management/[/bold]")
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from eyetable.notify import Mailer, NotifyError

    try:
        app_.state.group_runner.mailer = Mailer.from_env()
    except (NotifyError, ValueError) as exc:
        console.print(f"[yellow]note:[/yellow] group run emails are off: {exc}")
    mailer = app_.state.group_runner.mailer
    console.print(f"group run emails: {'via ' + mailer.host + ':' + str(mailer.port) if mailer else 'off (no EYETABLE_SMTP_HOST)'}")
    app_.state.group_runner.start()  # scheduled group runs happen inside this process
    console.print("scheduler: running (checks for due groups every 30 s)")
    uvicorn.run(app_, host=host, port=port)


@secrets_app.command("status")
def secrets_status() -> None:
    """How many stored secrets each key opens, and the settings sources may use. Shows no secrets."""
    from eyetable import vault

    store = _engine().store
    keys = key_ring()
    if not keys:
        _fail(f"{KEY_SETTING} is not set (.env)")
    table = Table("stored in", "current key", "old key", "unreadable")
    rows = vault.survey(store, keys)
    for r in rows:
        table.add_row(r["where"], str(r["current"]), str(r["old"]), str(r["unreadable"]))
    console.print(table)
    if any(r["old"] for r in rows):
        console.print("some secrets still need the old key: restart eyetable, then run [bold]eyetable secrets rotate[/bold]")
    elif "," in keys and not any(r["unreadable"] for r in rows):
        console.print(f"nothing needs the old key any more: delete the {OLD_KEY_SETTING} line from .env")
    console.print("settings sources may use: " + (", ".join(sorted(store.approved_env())) or "none"))
    for source, names in vault.refused_env(store).items():
        console.print(f"[yellow]refused:[/yellow] {source} uses {', '.join(names)}")


@secrets_app.command("new-key")
def secrets_new_key() -> None:
    """Put a new encryption key in .env, keeping the present one as the old key. Step 1 of replacing it."""
    import os

    from cryptography.fernet import Fernet

    from eyetable import vault
    from eyetable.config import env_file, replace_in_env

    store = _engine().store  # reads .env
    keys = key_ring()
    if not keys:
        _fail(f"{KEY_SETTING} is not set (.env), so there is no key to replace")
    rows = vault.survey(store, keys)
    if any(r["old"] for r in rows):
        _fail("the last replacement isn't finished: restart eyetable and run eyetable secrets rotate first")
    path = env_file()
    if path is None:
        _fail(f"there is no .env file; set {KEY_SETTING} to a new key and {OLD_KEY_SETTING} to the present one by hand")
    try:
        # the old key goes in first: if writing stops halfway, nothing is lost
        replace_in_env(path, KEY_SETTING, os.environ[KEY_SETTING],
                       {OLD_KEY_SETTING: os.environ[KEY_SETTING], KEY_SETTING: Fernet.generate_key().decode()})
    except (ValueError, OSError) as exc:
        _fail(str(exc))
    console.print(f"a new {KEY_SETTING} is in {path}; the one before it is now {OLD_KEY_SETTING}. Both open what's stored.\n"
                  "1. Copy the new key somewhere safe, such as a password manager. Keep the old one too: backups need it.\n"
                  "2. Restart eyetable.\n"
                  "3. Run [bold]eyetable secrets rotate[/bold].")


@secrets_app.command("rotate")
def secrets_rotate(
    force: Annotated[bool, typer.Option(help="Don't check that the server has been restarted with the new key.")] = False,
) -> None:
    """Encrypt every stored secret again with the current key. All of them or none. Step 2 of replacing it."""
    from eyetable import vault

    try:
        done = vault.rotate(_engine().store, key_ring(), force=force)
    except ValueError as exc:
        _fail(str(exc))
    console.print(f"{done} secret{'s' if done != 1 else ''} encrypted again with the current key")
    if "," in (key_ring() or ""):
        console.print(f"eyetable no longer needs the old key: delete the {OLD_KEY_SETTING} line from .env. Keep a copy of "
                      "the old key for as long as you keep database backups made before today.")


@secrets_app.command("allow")
def secrets_allow(names: Annotated[list[str], typer.Argument(help="Environment settings, such as CRM_DB_PASSWORD.")]) -> None:
    """Let sources use these settings as ${NAME}. A source can send them to wherever it points."""
    try:
        _engine().store.approve_env(names)
    except ValueError as exc:
        _fail(str(exc))
    console.print(f"sources may use {', '.join(names)}")


@secrets_app.command("disallow")
def secrets_disallow(name: str) -> None:
    """Stop sources using a setting. Ones that use it fail until it's allowed again."""
    if not _engine().store.disallow_env(name):
        _fail(f"{name} wasn't allowed")
    console.print(f"sources may no longer use {name}")


@app.command()
def gsheet(
    url: Annotated[str, typer.Argument(help="Google Sheets link (shared as 'Anyone with the link').")],
    mode: Annotated[str, typer.Option(help="replace or append, for tabs loaded before")] = "replace",
) -> None:
    """Load every tab of a Google Sheet into its own source "<file name>_<tab name>"."""
    try:
        load = _engine().ingest_gsheet(url, mode)
    except Exception as exc:
        _fail(str(exc))
    console.print(f"[bold]{load.title}[/bold]")
    table = Table("tab", "source", "status", "rows", "note")
    for plan, r in zip(load.tabs, load.results):
        color = {"succeeded": "green", "skipped": "yellow"}.get(r.status, "red")
        table.add_row(plan.tab, plan.source, f"[{color}]{r.status}[/{color}]", str(r.rows), r.error or "")
    console.print(table)
    if any(r.status == "failed" for r in load.results):
        raise typer.Exit(1)


def _directory():
    from eyetable.users import Directory

    s = load_settings()
    store = CoreStore(s.database_url, s.meta_schema, s.data_schema)
    store.init()
    return Directory(store)


@users_app.command("add")
def users_add(
    email: str,
    role: Annotated[str, typer.Option(help="super-admin, power-user, developer or read-only")] = "reader",
    see: Annotated[Optional[str], typer.Option(
        help='Which data they see: all, "all,-finance" (everything but), "sales,toys" (only those tags) or nothing. '
             "Left out, it stays as it was; a new user sees nothing yet. Super admins and power users see everything.")] = None,
) -> None:
    """Let someone sign in (or change their role). A super admin belongs to every customer."""
    from eyetable import access
    from eyetable.users import ROLE_NAMES, UsersError

    try:
        user = _directory().save_user(email, role, access=access.parse(see) if see else None)
    except UsersError as exc:
        raise typer.BadParameter(str(exc)) from None
    console.print(f"{user['email']}: {ROLE_NAMES[user['role']]}, sees {user['sees']}")


@users_app.command("list")
def users_list() -> None:
    """Every user, their role and when they last signed in."""
    from eyetable.users import ROLE_NAMES

    for u in _directory().users():
        seen = u["last_sign_in_at"].strftime("%Y-%m-%d %H:%M") + f" ({u['last_provider']})" if u["last_sign_in_at"] else "never signed in"
        console.print(f"{u['email']:40} {ROLE_NAMES[u['role']]:12} {seen}  sees {u['sees']}" + ("  DISABLED" if u["disabled"] else ""))


@users_app.command("remove")
def users_remove(email: str) -> None:
    """Stop someone signing in."""
    from eyetable.users import UsersError

    try:
        _directory().remove_user(email)
    except UsersError as exc:
        raise typer.BadParameter(str(exc)) from None
    console.print(f"{email} removed")
