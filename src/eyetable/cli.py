"""Command line interface: `eyetable --help`."""

import json
import re
from pathlib import Path
from typing import Annotated, Any, Optional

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
tenants_app = typer.Typer(help="Several organizations in one server, each with an eyetable and a database of its own.", no_args_is_help=True)
app.add_typer(tenants_app, name="tenants")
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

    from eyetable.api import DEFAULT_CORS_ORIGINS, DEFAULT_MAX_UPLOAD_BYTES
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
    from eyetable import serving
    from eyetable.notify import Mailer, NotifyError

    say = console.print
    try:
        mailer = Mailer.from_env()
    except (NotifyError, ValueError) as exc:
        mailer = None
        say(f"[yellow]note:[/yellow] group run emails are off: {exc}")

    def signin() -> SignIn:
        return SignIn(
            token,
            allowed=os.environ.get("EYETABLE_ALLOWED_USERS"),
            google_client_id=os.environ.get("EYETABLE_GOOGLE_SIGNIN_CLIENT_ID") or DEFAULT_GOOGLE_CLIENT_ID,
            ms_client_id=os.environ.get("EYETABLE_MS_CLIENT_ID"),
            ms_tenant_id=os.environ.get("EYETABLE_MS_TENANT_ID"),
            session_hours=float(os.environ.get("EYETABLE_SESSION_HOURS", "12")),
        )

    shared = {"cors_origins": origins or DEFAULT_CORS_ORIGINS,
              "max_upload_bytes": int(max_mb) * 1024 * 1024 if max_mb else DEFAULT_MAX_UPLOAD_BYTES}
    app_ = serving.server(s, token, signin, mailer, shared, say)
    console.print(f"source management: [bold]http://{host}:{port}/source_management/[/bold]")
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    console.print(f"group run emails: {'via ' + mailer.host + ':' + str(mailer.port) if mailer else 'off (no EYETABLE_SMTP_HOST)'}")
    app_.state.group_runner.start()  # scheduled group runs happen inside this process
    app_.state.fast_models.start()  # models' totals, after each load
    console.print("scheduler: running (checks for due groups every 30 s)")
    if hasattr(app_, "tenants"):  # after the home eyetable: its schedules don't wait for the others to start
        app_.tenants.start()
        for t in app_.tenants.list():
            if not t["home"]:
                console.print(f"tenant {t['label']}: " + ("running" if t["running"] else t["status"] if t["status"] != "active"
                                                         else "[red]couldn't start (see the log)[/red]"))
    logging.getLogger("uvicorn.access").addFilter(_hide_keys)  # some addresses end in ?key=...
    uvicorn.run(app_, host=host, port=port)


def _hide_keys(record: Any) -> bool:
    if isinstance(record.args, tuple):
        record.args = tuple(re.sub(r"([?&]key=)[^&\s]+", r"\1...", a) if isinstance(a, str) else a for a in record.args)
    return True


def _stored_secrets(store: CoreStore, keys: str | None) -> list[dict]:
    """Everything encrypted with this server's key: this eyetable's secrets, and the tenants' logins and keys."""
    from eyetable import vault

    control = _control()
    return vault.survey(store, keys) + ([{**r, "where": f"tenant directory: {r['where']}"} for r in vault.survey(control, keys)] if control else [])


@secrets_app.command("status")
def secrets_status() -> None:
    """How many stored secrets each key opens, and the settings sources may use. Shows no secrets."""
    from eyetable import vault

    store = _engine().store
    keys = key_ring()
    if not keys:
        _fail(f"{KEY_SETTING} is not set (.env)")
    table = Table("stored in", "current key", "old key", "unreadable")
    rows = _stored_secrets(store, keys)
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
    rows = _stored_secrets(store, keys)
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
        control = _control()
        if control:  # the tenants' logins and keys; each tenant's own secrets are under its own key, which stays as it is
            done += vault.rotate(control, key_ring(), force=force)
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


def _control():
    """The directory of tenants, if this server has several (EYETABLE_CONTROL_DATABASE_URL)."""
    import os

    from eyetable.control import Control

    load_settings()
    url = os.environ.get("EYETABLE_CONTROL_DATABASE_URL")
    if not url:
        return None
    control = Control(url, key_ring())
    control.init()
    return control


def _tenant(control, name: str | None) -> dict:
    """A tenant as someone names it (control.find_tenant); the home one if none is given."""
    from eyetable.users import UsersError

    found = control.find_tenant(name) if name else control.home()
    if not found:
        raise UsersError(f"there's no tenant named {name}")
    return found


def _directory(tenant: str | None = None):
    from eyetable.control import TenantPeople
    from eyetable.users import Directory, UsersError

    s = load_settings()
    control = _control()
    if control is None:
        if tenant:
            raise UsersError("this eyetable serves one organization; eyetable tenants setup makes it serve several")
        store = CoreStore(s.database_url, s.meta_schema, s.data_schema)
        store.init()
        return Directory(store)
    t = _tenant(control, tenant)
    if t["home"]:
        store = CoreStore(s.database_url, s.meta_schema, s.data_schema)
    else:
        from eyetable import provision

        store = CoreStore(control.open_tenant(t["id"])[0]["main"], provision.META_SCHEMA, provision.DATA_SCHEMA)
    store.init()
    return Directory(store, TenantPeople(control, t["id"]))


@users_app.command("add")
def users_add(
    email: str,
    role: Annotated[str, typer.Option(help="super-admin, power-user, developer or read-only")] = "reader",
    see: Annotated[Optional[str], typer.Option(
        help='Which data they see: all, "all,-finance" (everything but), "sales,toys" (only those tags) or nothing. '
             "Left out, it stays as it was; a new user sees nothing yet. Super admins and power users see everything.")] = None,
    tenant: Annotated[Optional[str], typer.Option(help='Which tenant to give them, such as "Acme / Prod", if the server has several (the home one). '
                                                  "Run it again for another: they keep the ones they have.")] = None,
) -> None:
    """Let someone sign in (or change their role). A super admin has every tenant."""
    from eyetable import access
    from eyetable.users import ROLE_NAMES, UsersError

    try:
        user = _directory(tenant).save_user(email, role, access=access.parse(see) if see else None)
    except UsersError as exc:
        raise typer.BadParameter(str(exc)) from None
    console.print(f"{user['email']}: {ROLE_NAMES[user['role']]}, sees {user['sees']}")


@users_app.command("list")
def users_list(
    tenant: Annotated[Optional[str], typer.Option(help="Which tenant's people, if the server has several (the home one).")] = None,
) -> None:
    """Every user, their role and when they last signed in."""
    from eyetable.users import ROLE_NAMES

    for u in _directory(tenant).users():
        seen = u["last_sign_in_at"].strftime("%Y-%m-%d %H:%M") + f" ({u['last_provider']})" if u["last_sign_in_at"] else "never signed in"
        console.print(f"{u['email']:40} {ROLE_NAMES[u['role']]:12} {seen}  sees {u['sees']}" + ("  DISABLED" if u["disabled"] else ""))


@users_app.command("remove")
def users_remove(
    email: str,
    tenant: Annotated[Optional[str], typer.Option(help="Which tenant to take from them, if the server has several (the home one).")] = None,
) -> None:
    """Stop someone signing in. With several tenants, it takes away one; they keep any others."""
    from eyetable.users import UsersError

    try:
        _directory(tenant).remove_user(email)
    except UsersError as exc:
        raise typer.BadParameter(str(exc)) from None
    console.print(f"{email} removed")


# -- tenants (tenants.py) ------------------------------------------------------------------

def _tenants():
    control = _control()
    if control is None or control.home() is None:
        _fail("this eyetable serves one organization; eyetable tenants setup makes it serve several")
    return control


@tenants_app.command("setup")
def tenants_setup(
    name: Annotated[str, typer.Option(help="Your own organization's name: the home tenant, which keeps today's data.")],
    yes: Annotated[bool, typer.Option("--yes", help="Don't ask before making the changes.")] = False,
) -> None:
    """Make this server serve several tenants. Shows what will change, and asks first.

    Makes the shared directory (a small database of its own) and copies everyone who may sign in to it.
    Each of your customers gets a tenant, Prod, still without an eyetable. No data moves: today's eyetable is the home
    tenant's. Stop the server first, and start it again after."""
    import os

    from eyetable import provision
    from eyetable.config import add_to_env, env_file
    from eyetable.control import Control
    from eyetable.users import UsersError

    s = load_settings()
    if not key_ring():
        _fail(f"{KEY_SETTING} is not set (.env): the tenants' logins are kept encrypted with it")
    provision_url = os.environ.get("EYETABLE_PROVISION_DATABASE_URL")
    if not provision_url:
        _fail("EYETABLE_PROVISION_DATABASE_URL is not set (.env); see Tenants in the README")
    path = env_file()
    control_url = os.environ.get("EYETABLE_CONTROL_DATABASE_URL")
    if not control_url and path is None:
        _fail("there's no .env file to put the new setting in")
    control = _control()
    if control and control.home():
        _fail(f"already done: {control.home()['name']} is the home tenant")

    store = CoreStore(s.database_url, s.meta_schema, s.data_schema)
    store.init()
    users, customers, members = store.list_users(), store.list_customers(), store.customer_members()
    names = {c["id"]: c["name"] for c in customers}
    of = {u["email"]: [names[i] for i in sorted(names) if u["email"] in members.get(i, [])] for u in users}
    home_name = name.strip()
    others = [c["name"] for c in customers if c["name"].lower() != home_name.lower()]
    goes: dict[str, list[str]] = {}  # whose tenants each person is given
    console.print(f"home tenant: [bold]{home_name}[/bold], with everything in eyetable today")
    console.print(f"customers, each with a tenant named Prod that has no eyetable yet: {', '.join(others) or 'none'}")
    for u in users:
        mine = of[u["email"]]
        goes[u["email"]] = [n if n in others else home_name for n in mine] or [home_name]
        if u["role"] == "admin":
            where = "super admin of every tenant"
        elif home_name in goes[u["email"]]:
            where = f"stays in {home_name}" + (f", and is given {', '.join(n for n in goes[u['email']] if n != home_name)}" if len(mine) > 1 else "")
        else:
            where = f"moves to {', '.join(mine)}: can't use eyetable until {'it' if len(mine) == 1 else 'one'} is set up"
        console.print(f"  {u['email']}: {where}")
    if os.environ.get("EYETABLE_ALLOWED_USERS"):
        console.print("[yellow]note:[/yellow] addresses on EYETABLE_ALLOWED_USERS that aren't users can still sign in, to the home tenant only")
    if not yes and not typer.confirm("Make these changes?"):
        raise typer.Exit(1)
    try:
        if not control_url:
            control_url = provision.create_control(provision_url)
            add_to_env(path, "EYETABLE_CONTROL_DATABASE_URL", control_url)
        control = Control(control_url, key_ring())
        control.init()
        made = {t["customer"]: t["id"] for t in control.list_tenants()}  # from a setup that was interrupted
        for other in others:
            if other not in made:
                made[other] = control.add_tenant("Prod", customer=other)["id"]
        for u in users:
            if not control.knows(u["email"]) and home_name not in goes[u["email"]]:
                control.copy_user(u, [made[n] for n in goes[u["email"]]])
        # last but for its own people: only now does the server accept the directory
        made[home_name] = control.add_tenant(home_name, home=True)["id"]
        for u in users:
            if not control.knows(u["email"]):
                control.copy_user(u, [made[n] for n in goes[u["email"]]])
    except (provision.ProvisionError, UsersError, ValueError) as exc:
        _fail(str(exc))
    if store.db.dialect.name == "postgresql":
        try:
            left = provision.fence(s.database_url, [os.environ.get(n) for n in (
                "EYETABLE_QUERY_DATABASE_URL", "EYETABLE_LIMITED_DATABASE_URL", "EYETABLE_AUTHOR_DATABASE_URL")])
            console.print(f"only {', '.join(left)} may connect to {home_name}'s database now")
        except Exception as exc:
            console.print(f"[yellow]note:[/yellow] couldn't close {home_name}'s database to other logins ({str(exc).splitlines()[0]}); "
                          "as the Postgres superuser, run REVOKE CONNECT ON DATABASE ... FROM PUBLIC")
    console.print("done: start the server again")


def _change_tenant(work) -> None:
    from eyetable.users import UsersError

    try:
        work()
    except UsersError as exc:
        _fail(str(exc))


@tenants_app.command("list")
def tenants_list() -> None:
    """Every tenant, whether it's running, and how many people it has."""
    table = Table("id", "customer", "tenant", "status", "people", "may reach")
    for t in _tenants().list_tenants():
        table.add_row(str(t["id"]), t["customer"], t["name"] + (" (home)" if t["home"] else ""), t["status"], str(t["users"]), ", ".join(t["allow"]))
    console.print(table)


@tenants_app.command("add")
def tenants_add(
    name: str,
    customer: Annotated[Optional[str], typer.Option(help="Whose it is; a new name is a new customer. Left out, the tenant's own name.")] = None,
) -> None:
    """Add a tenant (or finish one on the list): its own database, logins and encryption key. The server starts it within a minute.

    A customer can have several: eyetable tenants add Dev --customer "Acme"."""
    import os

    from eyetable import tenants

    control = _tenants()

    def work() -> None:
        t = control.find_tenant(f"{customer} / {name}" if customer else name) or control.add_tenant(name, customer=customer)
        tenants.create(control, t["id"], os.environ.get("EYETABLE_PROVISION_DATABASE_URL"))
        console.print(f"{t['label']} has its own eyetable now; the server starts it within a minute")

    _change_tenant(work)


@tenants_app.command("pause")
def tenants_pause(name: str, resume: Annotated[bool, typer.Option("--resume", help="Start it again.")] = False) -> None:
    """Stop a tenant's eyetable: nobody signs in and nothing loads. Its data stays."""
    control = _tenants()
    _change_tenant(lambda: control.pause_tenant(_tenant(control, name)["id"], not resume))
    console.print(f"{name} {'resumed' if resume else 'paused'}")


@tenants_app.command("allow")
def tenants_allow(name: str, addresses: Annotated[Optional[list[str]], typer.Argument(help="host:port, such as localhost:15432. None: clears the list.")] = None) -> None:
    """Which private addresses a tenant's sources may reach from this server. Replaces the list."""
    control = _tenants()
    _change_tenant(lambda: control.allow_addresses(_tenant(control, name)["id"], addresses or []))
    console.print(f"{name}'s sources may reach {', '.join(addresses) if addresses else 'public addresses only'}")
