"""Putting the server together: one eyetable, or one for each tenant behind a front door."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

from eyetable import provision, vault
from eyetable.api import create_app
from eyetable.config import Settings
from eyetable.credentials import KEY_SETTING, key_ring
from eyetable.engine import Engine
from eyetable.google_auth import GoogleConnection
from eyetable.keys import keep_history_for_keyed
from eyetable.network import Guard
from eyetable.query import QueryRunner
from eyetable.signin import SignIn
from eyetable.store import CoreStore

Say = Callable[[str], None]
NOTE = "[yellow]note:[/yellow]"


def one(store: CoreStore, engine: Engine, token: str, signin: SignIn, *, reader_url: str | None, limited_url: str | None,
        author_url: str | None, views_schema: str, keys: str | None, hook_key: str | None = None, mailer: Any = None,
        shared: dict[str, Any] | None = None, tenant: Any = None, say: Say) -> Any:
    """One eyetable, over an initialized store: its queries, saved views, Google sign-in and API."""
    vault.note_served(store, keys)
    for source, names in vault.refused_env(store).items():
        say(f"{NOTE} source {source} can't load: it uses {', '.join(names)}, which sources may not (see eyetable secrets status)")
    turned_on, left = keep_history_for_keyed(store)  # every table with a natural key keeps history
    if turned_on:
        say(f"history: now kept for {', '.join(turned_on)} (from each table's next load)")
    if left:
        say(f"{NOTE} history not kept for {', '.join(left)}: its natural key no longer holds (blank or repeated values); "
            "fix the data or choose another key")
    views = store.refresh_current_views()  # <table>_current beside every table: its current rows
    say(f"views: {len(views)} <table>_current view{'s' if len(views) != 1 else ''} of current rows")
    postgres = store.db.dialect.name == "postgresql"
    if reader_url is None and postgres:
        say(f"{NOTE} EYETABLE_QUERY_DATABASE_URL is not set, so the query window runs as the main database role (still "
            "read-only); scripts/setup-postgres.ps1 creates a SELECT-only role for it")
    if limited_url is None and postgres:
        say(f"{NOTE} EYETABLE_LIMITED_DATABASE_URL is not set, so people who may see only some tables can't run queries "
            "(see the README)")
    runner = QueryRunner(store, reader_url, float(os.environ.get("EYETABLE_QUERY_TIMEOUT_S", "30")), limited_url)
    author = None
    if author_url:  # saving views and procedures from the query window (authoring.py)
        from eyetable.authoring import Author, AuthorError

        try:
            author = Author(store, author_url, views_schema, reader=runner.reader)
            author.setup()
            runner.views_schema = author.schema if not author.problem else None
            if runner.limited and not author.problem:
                runner.limited.author = author
            say(f"views: saving to {author.schema}" if not author.problem else f"{NOTE} {author.problem}")
        except AuthorError as exc:
            say(f"{NOTE} {exc}")
            author = None
    app = create_app(
        engine, token, query_runner=runner, author=author, hook_key=hook_key, signin=signin, tenant=tenant,
        google=GoogleConnection(store, os.environ.get("GOOGLE_CLIENT_ID"), os.environ.get("GOOGLE_CLIENT_SECRET"), keys),
        **(shared or {}))
    app.state.group_runner.mailer = mailer
    return app


def server(settings: Settings, token: str, signin: Callable[[], SignIn], mailer: Any, shared: dict[str, Any], say: Say) -> Any:
    """What `eyetable serve` runs: the one eyetable, or (with EYETABLE_CONTROL_DATABASE_URL) the front door
    to every tenant's."""

    def home(tenant: Any = None, own: SignIn | None = None) -> Any:
        store = CoreStore(settings.database_url, settings.meta_schema, settings.data_schema)
        store.init()
        return one(store, Engine(store, scan_keys="background"),  # key scans after loads don't hold up the page
                   token, own or signin(), keys=key_ring(), hook_key=os.environ.get("EYETABLE_HOOK_KEY") or None,
                   reader_url=os.environ.get("EYETABLE_QUERY_DATABASE_URL") or None,
                   limited_url=os.environ.get("EYETABLE_LIMITED_DATABASE_URL") or None,
                   author_url=os.environ.get("EYETABLE_AUTHOR_DATABASE_URL") or None,
                   views_schema=os.environ.get("EYETABLE_VIEWS_SCHEMA") or provision.VIEWS_SCHEMA,
                   mailer=mailer, shared=shared, tenant=tenant, say=say)

    control_url = os.environ.get("EYETABLE_CONTROL_DATABASE_URL")
    if not control_url:
        return home()

    from eyetable.control import Control
    from eyetable.tenants import FrontDoor, Tenants
    from eyetable.users import Directory

    control = Control(control_url, key_ring())
    control.init()
    vault.note_served(control, key_ring())

    def build(row: dict[str, Any], link: Any, logins: dict[str, str] | None, key: str | None) -> Any:
        own = signin()
        if logins is None:
            store = None
        else:
            own.allowed = []  # EYETABLE_ALLOWED_USERS is the home eyetable's list
            store = CoreStore(logins["main"], provision.META_SCHEMA, provision.DATA_SCHEMA)
        own.directory = Directory(store, link.people)  # type: ignore[arg-type]
        if store is None:
            return home(link, own)
        store.network.guard = Guard(row["allow"])
        store.init()
        # Its environment is its own key and nothing else: a source can't use ${NAME} to read the server's settings
        engine = Engine(store, environ={KEY_SETTING: key or ""}, scan_keys="background", server_files=row["folders"])
        prefix = f"tenant {row['label']}: "
        return one(store, engine, token, own, keys=key, reader_url=logins["reader"], limited_url=logins["limited"],
                   author_url=logins["author"], views_schema=provision.VIEWS_SCHEMA, mailer=mailer, shared=shared,
                   tenant=link, say=lambda text: say(prefix + text))

    tenants = Tenants(control, build, signin(), token, os.environ.get("EYETABLE_PROVISION_DATABASE_URL") or None)
    door = FrontDoor(tenants)
    return door
