"""Making a tenant's own Postgres database, in one step: the database, four logins and the schemas.

The database and logins are named by the tenant's number, not its name, since anyone who can query
Postgres can list every database's name. Nobody but the tenant's own logins may connect to it:

  * main      owns the database; eyetable loads and keeps its records with it
  * reader    the query window: may only read the data
  * limited   the query window for people who see only some tables; given just those, as they query
  * author    saves views and procedures, in a schema of its own

Needs EYETABLE_PROVISION_DATABASE_URL: a login that may make databases and logins, and is used for
nothing else (scripts/setup-postgres.ps1 makes it).
"""

from __future__ import annotations

import secrets
from typing import Any

import sqlalchemy as sa

META_SCHEMA, DATA_SCHEMA, VIEWS_SCHEMA = "eyetable", "eyetable_raw", "eyetable_views"
LOGINS = {"main": "", "reader": "_query", "limited": "_limited", "author": "_author"}
CONNECTIONS = {"main": 25, "reader": 8, "limited": 8, "author": 5}  # one busy tenant can't use up the server's


class ProvisionError(ValueError):
    pass


def _run(url: sa.URL, *statements: str) -> None:
    engine = sa.create_engine(url, isolation_level="AUTOCOMMIT", poolclass=sa.NullPool)
    with engine.connect() as conn:
        for sql in statements:
            conn.exec_driver_sql(sql)


def _names(url: sa.URL, query: str) -> set[str]:
    engine = sa.create_engine(url, poolclass=sa.NullPool)
    with engine.connect() as conn:
        return set(conn.execute(sa.text(query)).scalars())


def create_database(provision_url: str, name: str, logins: dict[str, str]) -> dict[str, str]:
    """An empty database `name`, owned by its "main" login, that only `logins` ({what for: suffix}) may
    connect to. Returns each login's URL. Leaves nothing behind if it fails."""
    admin = sa.make_url(provision_url)
    roles = {what: name + suffix for what, suffix in logins.items()}
    urls: dict[str, sa.URL] = {}
    made: list[str] = []
    try:
        taken = _names(admin, "SELECT rolname FROM pg_roles") & set(roles.values()) \
            | _names(admin, "SELECT datname FROM pg_database") & {name}
        if taken:
            raise ProvisionError(f"Postgres already has {', '.join(sorted(taken))}; nothing was changed")
        for what, role in roles.items():
            password = secrets.token_urlsafe(32)  # letters, digits, - and _: nothing to quote
            _run(admin, f"CREATE ROLE {role} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION "
                        f"CONNECTION LIMIT {CONNECTIONS[what]} PASSWORD '{password}'")
            made.append(f"DROP ROLE {role}")
            urls[what] = admin.set(username=role, password=password, database=name)
        main = roles["main"]
        _run(admin, f"GRANT {main} TO CURRENT_USER", f"CREATE DATABASE {name} OWNER {main}")
        made.append(f"DROP DATABASE {name} WITH (FORCE)")
        _run(urls["main"], f"REVOKE CONNECT ON DATABASE {name} FROM PUBLIC",
             *(f"GRANT CONNECT ON DATABASE {name} TO {r}" for r in roles.values()))
        for what in ("reader", "limited"):
            if what in roles:
                _run(admin, f"ALTER ROLE {roles[what]} SET default_transaction_read_only = on",
                     f"ALTER ROLE {roles[what]} SET statement_timeout = '60s'")
        if "author" in roles:
            _run(admin, f"ALTER ROLE {roles['author']} SET statement_timeout = '300s'")
        if "reader" in roles:
            reader, author = roles["reader"], roles["author"]
            _run(urls["main"], f"CREATE SCHEMA {DATA_SCHEMA}", f"GRANT USAGE ON SCHEMA {DATA_SCHEMA} TO {reader}, {author}",
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA {DATA_SCHEMA} GRANT SELECT ON TABLES TO {reader}, {author}",
                 f"GRANT CREATE ON DATABASE {name} TO {author}")
            _run(urls["author"], f"CREATE SCHEMA {VIEWS_SCHEMA}", f"GRANT USAGE ON SCHEMA {VIEWS_SCHEMA} TO {reader}",
                 f"ALTER DEFAULT PRIVILEGES IN SCHEMA {VIEWS_SCHEMA} GRANT SELECT ON TABLES TO {reader}")
            _run(urls["main"], f"REVOKE CREATE ON DATABASE {name} FROM {author}")
        _run(admin, f"REVOKE {main} FROM CURRENT_USER")  # from here on, only the tenant's own logins get in
    except Exception as exc:
        for undo in reversed(made):
            try:
                _run(admin, undo)
            except Exception:
                pass  # what's left is named in the error Postgres gave
        if isinstance(exc, ProvisionError):
            raise
        raise ProvisionError(f"Postgres couldn't make the database: {str(getattr(exc, 'orig', exc)).splitlines()[0]}") from None
    return {what: url.render_as_string(hide_password=False) for what, url in urls.items()}


def create_tenant(provision_url: str, tenant_id: int) -> dict[str, str]:
    return create_database(provision_url, f"eyetable_t{int(tenant_id)}", LOGINS)


def create_control(provision_url: str) -> str:
    return create_database(provision_url, "eyetable_control", {"main": ""})["main"]


def fence(owner_url: str, others: list[str | None]) -> list[str]:
    """Close an existing database to every login but its owner and the ones in `others` (their URLs):
    by default Postgres lets any login connect to any database. Returns who may connect."""
    url = sa.make_url(owner_url)
    roles = sorted({sa.make_url(o).username for o in others if o} - {url.username})
    q: Any = lambda n: '"' + n.replace('"', '""') + '"'  # noqa: E731
    _run(url, *(f"GRANT CONNECT ON DATABASE {q(url.database)} TO {q(r)}" for r in [url.username, *roles]),
         f"REVOKE CONNECT ON DATABASE {q(url.database)} FROM PUBLIC")
    return [url.username, *roles]
