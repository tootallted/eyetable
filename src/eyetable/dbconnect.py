"""Database sources from a pasted connection string, one source per table or view.

Accepted connection strings:

  * ODBC, e.g. SQL Server / Azure SQL:
      Driver={ODBC Driver 18 for SQL Server};Server=tcp:x.database.windows.net,1433;
      Database=db;Uid=user;Pwd={secret};Encrypt=yes;TrustServerCertificate=no;
  * JDBC for SQL Server, as the Azure portal gives it, with or without jdbc: in
    front (it is turned into the ODBC form):
      jdbc:sqlserver://x.database.windows.net:1433;database=db;user=u@x;password={secret};
      encrypt=true;trustServerCertificate=false;loginTimeout=30;
  * a URL, e.g. postgresql://user:secret@host:5432/db (a jdbc: prefix is fine)

The password (Pwd=/Password= in ODBC and JDBC, or the URL's) is taken out of the
stored string and kept encrypted with EYETABLE_SECRET_KEY; it is put back only
to open a connection. If the ODBC driver the string names isn't installed, the
nearest installed version of the same driver is used (e.g. 18 -> 17).

Listing reads the database's own catalog (sys.objects + sys.partitions on SQL
Server, pg_class on Postgres, information schema elsewhere) so it is quick
even for large databases; row counts are the database's estimates.
"""

import fnmatch
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy.engine import make_url

from eyetable import entra
from eyetable.credentials import encrypt_secret
from eyetable.identifiers import shorten, sanitize, source_name
from eyetable.network import BlockedAddress, Guard, Network

DATASET_KEY = "data"
_PASSWORD_KEYS = {"pwd", "password"}
_DRIVER_FAMILY = re.compile(r"^ODBC Driver (\d+) for SQL Server$", re.I)
_DEFAULT_SQL_SERVER_DRIVER = "ODBC Driver 18 for SQL Server"
_URL_DRIVERS = {"postgres": "postgresql+psycopg", "postgresql": "postgresql+psycopg",
                "mysql": "mysql+pymysql", "mariadb": "mysql+pymysql"}
_JDBC_TO_ODBC = {"database": "Database", "databasename": "Database", "user": "Uid", "username": "Uid", "password": "PWD",
                 "encrypt": "Encrypt", "trustservercertificate": "TrustServerCertificate",
                 "integratedsecurity": "Trusted_Connection", "authentication": "Authentication",
                 "applicationintent": "ApplicationIntent"}
_JDBC_HANDLED = {"servername", "server", "portnumber", "port", "instancename", "hostnameincertificate", "logintimeout"}
_FORMATS = "Use an ODBC string, a JDBC sqlserver:// string, or a URL like postgresql://user:password@host:5432/db."


class ConnectionError_(ValueError):
    """A connection string that can't be used (named to avoid shadowing the builtin)."""


# -- ODBC strings -------------------------------------------------------------------

def parse_odbc(text: str) -> list[tuple[str, str]]:
    """key=value pairs of an ODBC connection string; values may be {braced} (}} escapes })."""
    pairs, i, n = [], 0, len(text)
    while i < n:
        while i < n and text[i] in "; \t\r\n":
            i += 1
        if i >= n:
            break
        eq = text.find("=", i)
        if eq < 0:
            raise ConnectionError_(f"expected key=value near {text[i:i + 20]!r}")
        key = text[i:eq].strip()
        i = eq + 1
        if i < n and text[i] == "{":
            i += 1
            value = []
            while i < n:
                if text[i] == "}":
                    if i + 1 < n and text[i + 1] == "}":
                        value.append("}")
                        i += 2
                        continue
                    i += 1
                    break
                value.append(text[i])
                i += 1
            else:
                raise ConnectionError_(f"the value of {key} has an opening {{ without a closing }}")
            val = "".join(value)
        else:
            end = text.find(";", i)
            end = n if end < 0 else end
            val = text[i:end].strip()
            i = end
        if not key:
            raise ConnectionError_("a key is missing before an =")
        pairs.append((key, val))
    return pairs


def _odbc_value(value: str) -> str:
    return "{" + value.replace("}", "}}") + "}" if re.search(r"[;{}\s=]", value) or value != value.strip() else value


def build_odbc(pairs: list[tuple[str, str]]) -> str:
    return ";".join(f"{k}={_odbc_value(v)}" for k, v in pairs) + ";"


def _get(pairs: list[tuple[str, str]], *keys: str) -> str | None:
    wanted = {k.lower() for k in keys}
    for k, v in pairs:
        if k.lower() in wanted:
            return v
    return None


def installed_driver(requested: str) -> tuple[str, str | None]:
    """(driver to use, warning). Falls back to another installed version of the same driver."""
    try:
        import pyodbc
    except ImportError:
        raise ConnectionError_("pyodbc isn't installed on the eyetable server (pip install pyodbc)") from None
    available = pyodbc.drivers()
    if requested in available:
        return requested, None
    family = _DRIVER_FAMILY.match(requested or "")
    if family:
        versions = sorted(
            (int(m.group(1)), d) for d in available if (m := _DRIVER_FAMILY.match(d))
        )
        if versions:
            wanted = int(family.group(1))
            best = min(versions, key=lambda v: (abs(v[0] - wanted), -v[0]))[1]
            return best, f"{requested} isn't installed on the eyetable server, so {best} is used instead."
    raise ConnectionError_(
        f"the ODBC driver {requested!r} isn't installed on the eyetable server "
        f"(installed: {', '.join(available) or 'none'})"
    )


def parse_jdbc(text: str) -> tuple[list[tuple[str, str]], dict[str, Any], list[str]]:
    """A sqlserver://host:port;key=value;... string as (ODBC pairs, extra config, warnings)."""
    address, _, rest = text[len("sqlserver://"):].partition(";")
    props = {k.lower(): v for k, v in parse_odbc(rest)}
    address, _, port = address.partition(":")
    host, _, instance = address.partition("\\")
    host = host or props.get("servername") or props.get("server")
    port = port or props.get("portnumber") or props.get("port")
    instance = instance or props.get("instancename")
    if not host:
        raise ConnectionError_("the connection string has no server after sqlserver://")
    server = host + (f"\\{instance}" if instance else "")
    pairs = [("Driver", installed_driver(_DEFAULT_SQL_SERVER_DRIVER)[0]),
             ("Server", f"tcp:{server},{port}" if port else server)]
    for key, value in props.items():
        if key in _JDBC_TO_ODBC:
            pairs.append((_JDBC_TO_ODBC[key], {"true": "yes", "false": "no"}.get(value.lower(), value)))
    # the certificate check against the server's own name already covers *.database.windows.net
    certificate = props.get("hostnameincertificate")
    if certificate and not fnmatch.fnmatch(host.lower(), certificate.lower()):
        pairs.append(("HostNameInCertificate", certificate))
    timeout = props.get("logintimeout", "")
    extra = {"login_timeout": int(timeout)} if timeout.isdigit() and int(timeout) > 0 else {}
    ignored = sorted(set(props) - set(_JDBC_TO_ODBC) - _JDBC_HANDLED)
    return pairs, extra, [f"Ignored settings with no ODBC equivalent: {', '.join(ignored)}."] if ignored else []


# -- prepared connections ---------------------------------------------------------------

@dataclass
class Prepared:
    config: dict[str, Any]  # stored in each source: no plain password
    password: str | None  # the plain password, for this request only
    server: str
    database: str
    warnings: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.server}/{self.database}" if self.database else self.server


def prepare(text: str, secret_key: str | None) -> Prepared:
    text = (text or "").strip()
    if not text:
        raise ConnectionError_("paste a connection string")
    from eyetable import dynamics

    if dynamics.is_dynamics(text):  # Business Central or Dynamics 365, through their web APIs
        found, secret = dynamics.prepare(parse_odbc(text))
        if secret:
            found.config["password"] = encrypt_secret(secret, secret_key)
        return found
    text = re.sub(r"^jdbc:", "", text, flags=re.I)
    jdbc = text.lower().startswith("sqlserver://")
    warnings: list[str] = []
    if "://" in text.split(";")[0] and not jdbc:
        scheme, sep, rest = text.partition("://")
        try:
            url = make_url(_URL_DRIVERS.get(scheme.lower(), scheme) + sep + rest)
        except Exception as exc:
            raise ConnectionError_(f"that URL couldn't be read ({exc})") from None
        query = dict(url.query)  # jdbc:postgresql://host/db?user=u&password=p
        password = url.password or query.pop("password", None)
        url = url.set(username=url.username or query.pop("user", None), query=query)
        # URL.set(password=None) means "unchanged", so drop it explicitly
        stored = url._replace(password=None).render_as_string(hide_password=False)
        config = {"url": stored}
        server = url.host or url.drivername
        database = url.database or ""
    else:
        pairs, extra, warnings = parse_jdbc(text) if jdbc else (parse_odbc(text), {}, [])
        if not _get(pairs, "driver"):
            raise ConnectionError_("the connection string has no Driver={...}; or paste a URL like postgresql://…")
        password = _get(pairs, *_PASSWORD_KEYS)
        kept = [(k, v) for k, v in pairs if k.lower() not in _PASSWORD_KEYS]
        if (_get(pairs, "authentication") or "").lower() in entra.INTERACTIVE:
            # Microsoft Entra with MFA: eyetable signs in and hands the driver a token (see entra.py)
            user = _get(pairs, "uid", "user id", "user")
            kept = [(k, v) for k, v in kept if k.lower() not in ("authentication", "uid", "user id", "user")]
            # Dataverse turns the server name into an address and can't read "tcp:" in it
            kept = [(k, re.sub(r"^tcp:", "", v, flags=re.I) if k.lower() in ("server", "address", "addr", "data source")
                     and entra.is_dataverse(v) else v) for k, v in kept]
            extra = {**extra, "entra": entra.sign_in_request(user, _get(pairs, "server", "address", "addr", "data source") or "")}
            password = None
        config = {"odbc": build_odbc(kept), **extra}
        server = re.sub(r"^tcp:", "", _get(pairs, "server", "address", "addr", "data source") or "?", flags=re.I)
        server = re.sub(r",\d+$", "", server)  # the port isn't worth showing
        database = _get(pairs, "database", "initial catalog") or ""
    if password and re.fullmatch(r"\s*(your_password_here|<password>|\*+|x{3,}|password)\s*", password, re.I):
        raise ConnectionError_("the connection string still has a placeholder password; put the real one in")
    if password:
        config["password"] = encrypt_secret(password, secret_key)
    return Prepared(config, password or None, server, database, warnings)


_DEFAULT_PORTS = {"postgresql": 5432, "mysql": 3306, "mariadb": 3306, "mssql": 1433, "oracle": 1521}
_SERVER_KEYS = ("server", "address", "addr", "data source")


def _odbc_through_jump(pairs: list[tuple[str, str]], jump: str, driver: str, network: Network) -> list[tuple[str, str]]:
    """An ODBC string's server swapped for a tunnel through the jump box (jumpbox.py)."""
    server = _get(pairs, *_SERVER_KEYS)
    if not server:
        raise ConnectionError_("the connection string has no Server=, so there's nothing to reach through the jump box")
    address = re.sub(r"^tcp:", "", server.strip(), flags=re.I)
    host, _, port = address.partition(",")
    host, _, instance = host.partition("\\")
    if instance and not port:
        raise ConnectionError_("through a jump box, give the server's port instead of an instance name "
                               "(Server=host,1433): the instance lookup can't go through the tunnel")
    if not port.strip().isdigit() and port:
        raise ConnectionError_(f"the server's port {port!r} isn't a number")
    local = network.forward(jump, host.strip(), int(port or 1433))
    out = [(k, f"tcp:127.0.0.1,{local}" if k.lower() in _SERVER_KEYS else v) for k, v in pairs]
    # the certificate is still checked against the server's own name (ODBC Driver 18 and later)
    family = _DRIVER_FAMILY.match(driver or "")
    if family and int(family.group(1)) >= 18 and not _get(pairs, "hostnameincertificate"):
        out.append(("HostNameInCertificate", host.strip()))
    return out


def _url_through_jump(url, jump: str, network: Network):
    """A URL's host swapped for a tunnel through the jump box. Postgres keeps the host name (for its
    certificate check) and connects to hostaddr instead."""
    if not url.host:
        raise ConnectionError_("the URL has no host, so there's nothing to reach through the jump box")
    port = url.port or _DEFAULT_PORTS.get(url.get_backend_name())
    if not port:
        raise ConnectionError_(f"give the port in the URL ({url.drivername}://host:port/...) to go through a jump box")
    local = network.forward(jump, url.host, int(port))
    if url.get_backend_name() == "postgresql":
        return url.set(port=local).update_query_dict({"hostaddr": "127.0.0.1"})
    return url.set(host="127.0.0.1", port=local)


# -- a tenant's connections (network.py): only settings known to do no more than connect to their host ------

_TENANT_URLS = {"postgresql+psycopg", "mysql+pymysql", "mariadb+pymysql"}
_TENANT_URL_SETTINGS = {"sslmode", "connect_timeout", "application_name", "charset"}
_TENANT_ODBC_SETTINGS = {
    "driver", "server", "database", "initial catalog", "uid", "user id", "user", "encrypt", "trustservercertificate",
    "hostnameincertificate", "applicationintent", "multisubnetfailover", "app", "application name", "language",
    "connection timeout", "connect timeout", "timeout", "mars_connection", "authentication", "columnencryption"}
_PLAIN_HOST = re.compile(r"[A-Za-z0-9._:\-]+")


def tenant_address(config: dict[str, Any]) -> tuple[str, int]:
    """The host and port a tenant's connection goes to; refuses one that could do anything but connect
    there (open a file on the server, sign in as the server, name a second address)."""
    if "odbc" in config:
        pairs = parse_odbc(config["odbc"])
        names = [k.strip().lower() for k, _ in pairs]
        bad = sorted({n for n in names if n not in _TENANT_ODBC_SETTINGS})
        if bad or len(set(names)) != len(names):
            raise ConnectionError_("the connection string has settings that can't be used here"
                                   + (f": {', '.join(bad)}" if bad else " (one is given twice)"))
        if not _DRIVER_FAMILY.match(_get(pairs, "driver") or ""):
            raise ConnectionError_("use Driver={ODBC Driver 18 for SQL Server} here")
        auth = (_get(pairs, "authentication") or "").lower()
        if auth not in ("", "sqlpassword", "activedirectorypassword", "activedirectoryserviceprincipal"):
            raise ConnectionError_(f"Authentication={auth} can't be used here")
        address = re.sub(r"^tcp:", "", (_get(pairs, "server") or "").strip(), flags=re.I)
        host, _, port = address.partition(",")
        if "\\" in host:
            raise ConnectionError_("give the server's port instead of an instance name (Server=host,1433)")
        port = port.strip() or "1433"
    else:
        url = make_url(config["url"])
        if url.drivername not in _TENANT_URLS:
            raise ConnectionError_(f"{url.drivername}:// connections can't be used here: use postgresql://, mysql:// or a "
                                   "SQL Server connection string")
        bad = sorted(set(url.query) - _TENANT_URL_SETTINGS)
        if bad:
            raise ConnectionError_(f"the URL has settings that can't be used here: {', '.join(bad)}")
        host, port = url.host or "", str(url.port or _DEFAULT_PORTS[url.get_backend_name()])
    if not _PLAIN_HOST.fullmatch(host.strip()) or not port.isdigit():
        raise ConnectionError_("the connection needs one plain host name (and port)")
    return host.strip(), int(port)


def _allowed(guard: Guard, where: tuple[str, int]) -> list[str]:
    try:
        return guard.check(*where)
    except BlockedAddress as exc:
        raise ConnectionError_(str(exc)) from None


def _guard_url(engine: sa.Engine, guard: Guard, where: tuple[str, int] | None) -> None:
    """Check each new connection's address as it's made, and for Postgres connect to the one checked."""
    postgres = engine.dialect.name == "postgresql"

    @sa.event.listens_for(engine, "do_connect")
    def _checked(dialect, record, cargs, cparams):
        found = _allowed(guard, where) if where else None
        if postgres:
            if found:
                cparams["hostaddr"] = found[0]
            # a server that asks who we are gets the password given for it, never the server's own sign-in
            cparams.update(gssencmode="disable", require_auth="password,md5,scram-sha-256,none")


def make_engine(config: dict[str, Any], password: str | None = None, login_timeout: int = 20,
                fast: bool = False, network: Network | None = None) -> tuple[sa.Engine, list[str]]:
    """An engine for a (decrypted) connection config, and any warnings. `fast`: send many rows in one
    round trip on SQL Server (for loading into a destination). With config["jump"], the database is
    reached through that jump box (jumpbox.py)."""
    if "dynamics" in config:
        raise ConnectionError_("Dynamics can only be loaded from; pick a database here")
    password = password if password is not None else config.get("password")
    warnings: list[str] = []
    network = network or Network()
    guard = network.guard
    where = tenant_address(config) if guard else None
    if "odbc" in config:
        pairs = parse_odbc(config["odbc"])
        driver = _get(pairs, "driver")
        use, warning = installed_driver(driver)
        if warning:
            warnings.append(warning)
        pairs = [(k, use if k.lower() == "driver" else v) for k, v in pairs]
        if config.get("jump"):
            pairs = _odbc_through_jump(pairs, config["jump"], use, network)
        if password:
            pairs.append(("PWD", password))
        odbc = build_odbc(pairs)
        engine = sa.create_engine(
            "mssql+pyodbc:///?odbc_connect=" + urllib.parse.quote_plus(odbc),
            connect_args={"timeout": config.get("login_timeout", login_timeout)}, pool_pre_ping=True,
            **({"fast_executemany": True} if fast else {}),
        )
        if config.get("entra"):
            tokens, sign_in = network.sign_ins(), config["entra"]

            @sa.event.listens_for(engine, "do_connect")
            def _with_token(dialect, record, cargs, cparams):  # a fresh token for every new connection
                cparams["attrs_before"] = {entra.SQL_COPT_SS_ACCESS_TOKEN: entra.token_struct(tokens.token(**sign_in))}
                return entra.connect_with_retry(dialect.loaded_dbapi, cargs, cparams)
        if guard and not config.get("jump"):
            sa.event.listen(engine, "do_connect", lambda *_: _allowed(guard, where) and None, insert=True)
        return engine, warnings
    url = make_url(config["url"])
    if password:
        url = url.set(password=password)
    if config.get("jump"):
        url = _url_through_jump(url, config["jump"], network)
    try:
        engine = sa.create_engine(url, pool_pre_ping=True)
        if guard:
            _guard_url(engine, guard, None if config.get("jump") else where)
        return engine, warnings
    except sa.exc.NoSuchModuleError:
        raise ConnectionError_(f"eyetable doesn't know {url.drivername}:// connections. {_FORMATS}") from None
    except ImportError as exc:
        raise ConnectionError_(f"the {exc.name} driver for {url.drivername} isn't installed on the eyetable server") from None


_NOISE = {"invalid connection string attribute", "login timeout expired"}


def friendly(exc: Exception) -> str:
    """A database driver error as a readable sentence or two, with a hint for common causes."""
    orig = getattr(exc, "orig", exc)
    args = getattr(orig, "args", ())
    # pyodbc errors are (sqlstate, message); the message is what matters
    text = args[1] if len(args) >= 2 and isinstance(args[1], str) else (str(orig) or type(exc).__name__)
    text = re.sub(r"\(Background on this error.*", "", text, flags=re.S)
    text = re.sub(r"\[[^\]]*\]", "", text)  # [Microsoft][ODBC Driver 17 for SQL Server] prefixes
    text = re.sub(r"\(\d+\)|\(SQL\w+\)", "", text)  # native error numbers, (SQLDriverConnect)
    parts: list[str] = []
    for part in re.split(r";|\r?\n|\\r\\n", text):
        part = part.strip(" .\t")
        if part and part.lower() not in _NOISE and part not in parts:
            parts.append(part)
    text = ". ".join(parts) or type(exc).__name__
    lowered = text.lower()
    if "cannot open database" in lowered:
        text = re.sub(r"^Login failed for user [^.]*\.\s*", "", text)
        text += ". The database doesn't exist on that server yet, or this login has no access to it."
    elif "client with ip address" in lowered and "not allowed" in lowered:
        text += ". Add this IP to the server's firewall rules (in Azure: the SQL server's Networking page)."
    elif "login failed" in lowered and "invalid uri" not in lowered:
        text += ". Check the user name (Uid) and password (Pwd), or which account signed in with Microsoft."
    elif "not found or not accessible" in lowered or "timed out" in lowered or "could not translate host" in lowered:
        text += (". Check the server name and port, that the server accepts remote (TCP) connections, "
                 "and that no firewall blocks this PC.")
    return text[:600]


_MSSQL_OBJECTS = """
    SELECT s.name, o.name, CASE o.type WHEN 'V' THEN 'view' ELSE 'table' END, {rows}
    FROM sys.objects o JOIN sys.schemas s ON s.schema_id = o.schema_id
    WHERE o.type IN ('U', 'V') AND o.is_ms_shipped = 0
    ORDER BY s.name, o.name
"""
_MSSQL_ROWS = "(SELECT SUM(p.rows) FROM sys.partitions p WHERE p.object_id = o.object_id AND p.index_id IN (0, 1))"


def _mssql_objects(engine: sa.Engine) -> list[tuple]:
    """SQL Server's tables and views, with row estimates where sys.partitions exists (Dataverse has none)."""
    try:
        with engine.connect() as conn:
            return conn.execute(sa.text(_MSSQL_OBJECTS.format(rows=_MSSQL_ROWS))).all()
    except entra.EntraSignInNeeded:
        raise
    except sa.exc.DBAPIError as exc:
        if "partitions" not in str(exc):
            raise
    with engine.connect() as conn:  # a fresh connection: the failed one may have been closed
        return conn.execute(sa.text(_MSSQL_OBJECTS.format(rows="NULL"))).all()


def list_objects(engine: sa.Engine) -> list[dict[str, Any]]:
    """Every user table and view: schema, name, kind ('table'/'view') and estimated rows."""
    from eyetable.connectors.database import is_system_schema
    dialect = engine.dialect.name
    try:
        if dialect == "mssql":
            rows = _mssql_objects(engine)
        else:
            with engine.connect() as conn:
                if dialect == "postgresql":
                    rows = conn.execute(sa.text("""
                        SELECT n.nspname, c.relname, CASE c.relkind WHEN 'v' THEN 'view' WHEN 'm' THEN 'view' ELSE 'table' END,
                               CASE WHEN c.relkind IN ('r', 'p') AND c.reltuples >= 0 THEN c.reltuples::bigint END
                        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                        WHERE c.relkind IN ('r', 'p', 'v', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema')
                          AND n.nspname NOT LIKE 'pg_toast%' AND n.nspname NOT LIKE 'pg_temp%'
                        ORDER BY n.nspname, c.relname
                    """)).all()
                else:
                    insp = sa.inspect(conn)
                    rows = []
                    for schema in insp.get_schema_names():
                        if is_system_schema(schema):
                            continue
                        rows += [(schema, t, "table", None) for t in insp.get_table_names(schema=schema)]
                        rows += [(schema, v, "view", None) for v in insp.get_view_names(schema=schema)]
    except entra.EntraSignInNeeded:
        raise
    except Exception as exc:
        raise ConnectionError_(f"couldn't connect: {friendly(exc)}") from None
    return [
        {"schema": s, "name": n, "kind": k, "rows": int(r) if r is not None else None}
        for s, n, k, r in rows if not is_system_schema(s)
    ]


def suggested_name(database: str, schema: str, name: str) -> str:
    parts = [database] if database else []
    if schema.lower() not in ("dbo", "public", "main", "v2.0", "dataverse"):
        parts.append(schema)
    parts.append(name)
    return source_name("_".join(sanitize(p) for p in parts))


def source_config(prepared: Prepared, schema: str, table: str, kind: str) -> dict[str, Any]:
    return {**prepared.config, "schema": schema, "table": table, "kind": kind, "label": prepared.label}


def shorten_label(label: str) -> str:
    return shorten(label, 120)


# -- the tables of a database source -----------------------------------------------------

def db_tables(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The tables and views a database source loads: [{key, schema, table, kind, name}].

    `key` names its dataset (runs and the catalog), `name` its table in core
    storage (<source>__<name>). A source made with one table has key and name
    "data", so its table and its queries by source name stay as they were.
    """
    if config.get("tables"):
        return config["tables"]
    return [{"key": DATASET_KEY, "schema": config["schema"], "table": config["table"],
             "kind": config.get("kind", "table"), "name": DATASET_KEY}]


def choose_tables(current: list[dict[str, Any]], chosen: list[dict[str, str]]) -> list[dict[str, Any]]:
    """The new list of tables: chosen ones already there are kept as they were; new ones get a key and a name."""
    by_object = {(i["schema"], i["table"]): i for i in current}
    out: list[dict[str, Any]] = []
    for c in chosen:
        item = by_object.get((c["schema"], c["name"]))
        if item and item not in out:
            out.append(item)
    names = {i["name"] for i in out} | {DATASET_KEY}
    for c in chosen:
        if (c["schema"], c["name"]) in by_object:
            continue
        name = sanitize(c["name"])
        if name in names:
            name = sanitize(f"{c['schema']}_{c['name']}")
        base, n = name, 2
        while name in names:
            name, n = f"{base}_{n}", n + 1
        names.add(name)
        out.append({"key": f"{c['schema']}.{c['name']}", "schema": c["schema"], "table": c["name"],
                    "kind": c.get("kind") or "table", "name": name})
        by_object[(c["schema"], c["name"])] = out[-1]
    return out
