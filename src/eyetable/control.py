"""The server's shared directory, when it serves several tenants: the customers and their tenants, the
people who may sign in and which tenants each is given, and the tenants' API tokens. No tenant's data is in it.

It's a database of its own (EYETABLE_CONTROL_DATABASE_URL), which only the server's sign-in and the
super admins' pages use. Without that setting there's one eyetable, for one organization, and
everyone is in its own database, as before.

  * A tenant has a database, database logins and an encryption key of its own (provision.py). The
    logins' passwords and the key are kept here, encrypted with EYETABLE_SECRET_KEY.
  * The home tenant is the eyetable that was there first: its data stays in EYETABLE_DATABASE_URL.
  * A customer has one tenant or several (dev, test, prod). It's the customer that is billed.
  * Each person is given tenants one by one, with a role in each. Being given one of a customer's says
    nothing about the rest. A super admin is given none, and can look at any.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import secrets
from typing import Any

import sqlalchemy as sa

from eyetable import billing
from eyetable.credentials import decrypt_secrets, encrypt_secret
from eyetable.people import PeopleTables, make_people_tables
from eyetable.store import UTCDateTime
from eyetable.users import UsersError

TOKEN_PREFIX = "ett1."
PENDING, ACTIVE, PAUSED = "pending", "active", "paused"
MEMBER = "member"
TENANT_ROLES = ("power", "operator", "reader")


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def label(customer: str, tenant: str) -> str:
    """What to call a tenant: "Acme \u00b7 Prod", or just "Acme" for one with its customer's own name."""
    return tenant if customer.lower() == tenant.lower() else f"{customer} \u00b7 {tenant}"


def _clean(name: str, what: str) -> str:
    name = (name or "").strip()
    if not name or len(name) > 80:
        raise UsersError(f"{what} needs a name of 1 to 80 characters")
    return name


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Control(PeopleTables):
    def __init__(self, url: str, secret_key: str | None):
        self.db = sa.create_engine(url, pool_pre_ping=True)
        self.secret_key = secret_key
        self.metadata = sa.MetaData()
        make_people_tables(self, UTCDateTime)
        # users.role here is "admin" or MEMBER: what a member may do, and which data they see, is in `members`
        self.members = sa.Table(
            "members",
            self.metadata,
            sa.Column("email", sa.String(254), primary_key=True),
            sa.Column("tenant_id", sa.Integer, primary_key=True, autoincrement=False, index=True),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("access", sa.JSON(none_as_null=True)),  # which data they see there (access.py); empty: nothing yet
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        self.customers = sa.Table(
            "customers",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("name", sa.String(80), nullable=False, unique=True),
            sa.Column("created_at", UTCDateTime(), nullable=False),
        )
        self.tenants = sa.Table(
            "tenants",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("code", sa.String(16), nullable=False, unique=True),  # in its own web addresses: says nothing about who it is
            sa.Column("customer_id", sa.Integer, nullable=False),
            sa.Column("name", sa.String(80), nullable=False),  # a customer's own have different names
            sa.Column("home", sa.Boolean, nullable=False),
            sa.Column("status", sa.String(16), nullable=False),  # pending (no database yet), active or paused
            sa.Column("logins", sa.JSON(none_as_null=True)),  # {"main", "reader", "limited", "author"}: encrypted URLs
            sa.Column("secret_key", sa.Text),  # what its stored secrets are encrypted with, itself encrypted
            sa.Column("allow", sa.JSON(none_as_null=True)),  # private "host:port"s its sources may reach (network.Guard)
            sa.Column("folders", sa.JSON(none_as_null=True)),  # folders on the server its file sources may read (filesets.py)
            sa.Column("next_id", sa.Integer),  # the tenant this one is promoted to (promote.py): the same customer's
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        self.tenant_names = sa.Index("ux_tenants_customer_name", self.tenants.c.customer_id, self.tenants.c.name, unique=True)
        self.api_tokens = sa.Table(
            "api_tokens",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("tenant_id", sa.Integer, nullable=False, index=True),
            sa.Column("name", sa.String(80), nullable=False),
            sa.Column("role", sa.String(16), nullable=False),
            sa.Column("token_hash", sa.String(64), nullable=False, unique=True),  # the token itself is shown once
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("created_by", sa.String(254)),
        )
        # What each customer is billed (billing.py); no row: the defaults
        self.billing_plans = sa.Table(
            "billing_plans",
            self.metadata,
            sa.Column("customer_id", sa.Integer, primary_key=True, autoincrement=False),
            sa.Column("base_cents", sa.Integer, nullable=False),
            sa.Column("included", sa.Integer, nullable=False),
            sa.Column("extra_cents", sa.Integer, nullable=False),
            sa.Column("notice_days", sa.Integer, nullable=False),
            sa.Column("cancelled_at", UTCDateTime()),
            sa.Column("cancelled_by", sa.String(254)),
            sa.Column("last_day", sa.Date),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
        # Each month's most sources at once, with that month's prices
        self.billing_months = sa.Table(
            "billing_months",
            self.metadata,
            sa.Column("customer_id", sa.Integer, primary_key=True, autoincrement=False),
            sa.Column("month", sa.String(7), primary_key=True),  # 2027-01
            sa.Column("sources", sa.Integer, nullable=False),
            sa.Column("base_cents", sa.Integer, nullable=False),
            sa.Column("included", sa.Integer, nullable=False),
            sa.Column("extra_cents", sa.Integer, nullable=False),
        )
        self.server_state = sa.Table(
            "server_state",
            self.metadata,
            sa.Column("name", sa.String(64), primary_key=True),
            sa.Column("value", sa.Text, nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )

    def init(self) -> None:
        with self.db.begin() as conn:
            there = sa.inspect(conn)
            older = there.has_table("tenants") and "customer_id" not in {c["name"] for c in there.get_columns("tenants")}
            self.metadata.create_all(conn)
            if older:
                self._upgrade(conn)
            if there.has_table("tenants"):
                have = {c["name"] for c in sa.inspect(conn).get_columns("tenants")}
                for name, kind in (("folders", "JSON"), ("next_id", "INTEGER")):  # added later
                    if name not in have:
                        conn.exec_driver_sql(f"ALTER TABLE tenants ADD COLUMN {name} {kind}")

    def _upgrade(self, conn: sa.Connection) -> None:
        """A directory from before customers had tenants: each tenant gets a customer of its own, with the
        same name and number, and each person is given the one tenant they belonged to."""
        for sql in ("ALTER TABLE tenants ADD COLUMN customer_id INTEGER",
                    "UPDATE tenants SET customer_id = id",
                    "INSERT INTO customers (id, name, created_at) SELECT id, name, created_at FROM tenants",
                    "INSERT INTO members (email, tenant_id, role, access, created_at, updated_at) "
                    "SELECT email, tenant_id, role, access, created_at, updated_at FROM users WHERE tenant_id IS NOT NULL AND role <> 'admin'",
                    f"UPDATE users SET role = '{MEMBER}', access = NULL WHERE role <> 'admin'",
                    "DROP INDEX IF EXISTS ix_users_tenant_id",
                    "ALTER TABLE users DROP COLUMN tenant_id",
                    "ALTER TABLE billing_plans RENAME COLUMN tenant_id TO customer_id",
                    "ALTER TABLE billing_months RENAME COLUMN tenant_id TO customer_id"):
            conn.exec_driver_sql(sql)
        if conn.dialect.name == "postgresql":  # (SQLite can't drop a constraint: there, names stay different everywhere)
            conn.exec_driver_sql("ALTER TABLE tenants ALTER COLUMN customer_id SET NOT NULL")
            conn.exec_driver_sql("SELECT setval(pg_get_serial_sequence('customers', 'id'), (SELECT max(id) FROM customers)) FROM customers LIMIT 1")
            for u in sa.inspect(conn).get_unique_constraints("tenants"):
                if u["column_names"] == ["name"]:
                    conn.exec_driver_sql(f'ALTER TABLE tenants DROP CONSTRAINT "{u["name"]}"')
        self.tenant_names.create(conn)

    def get_state(self, name: str) -> str | None:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.server_state.c.value).where(self.server_state.c.name == name)).scalar()

    def set_state(self, name: str, value: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.server_state).where(self.server_state.c.name == name))
            conn.execute(sa.insert(self.server_state).values(name=name, value=value, updated_at=_now()))

    # -- tenants -------------------------------------------------------------------

    def list_tenants(self) -> list[dict[str, Any]]:
        """Each tenant, home first and then by customer, without its logins or key. `label` is what to call it."""
        t, c, m = self.tenants.c, self.customers.c, self.members.c
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.tenants, c.name.label("customer")).join(self.customers, c.id == t.customer_id)
                                .order_by(t.home.desc(), c.name, t.name)).mappings().all()
            counts = dict(conn.execute(sa.select(m.tenant_id, sa.func.count()).group_by(m.tenant_id)).all())
        return [{**{k: r[k] for k in ("id", "code", "name", "customer_id", "customer", "home", "status", "next_id", "created_at", "updated_at")},
                 "label": label(r["customer"], r["name"]), "allow": r["allow"] or [], "folders": r["folders"] or [], "users": counts.get(r["id"], 0)} for r in rows]

    def find_tenant(self, said: str) -> dict[str, Any] | None:
        """The tenant someone means: its id, "Acme / Prod", "Prod" if only one has that name, or "Acme" if it has only one."""
        said, all_ = said.strip().lower(), self.list_tenants()
        for same in (lambda t: str(t["id"]) == said,
                     lambda t: said in {f"{t['customer']}{sep}{t['name']}".lower() for sep in ("/", " / ", " \u00b7 ")},
                     lambda t: t["name"].lower() == said,
                     lambda t: t["customer"].lower() == said):
            found = [t for t in all_ if same(t)]
            if len(found) > 1:
                raise UsersError(f"which one? {', '.join(t['customer'] + ' / ' + t['name'] for t in found)}", 409)
            if found:
                return found[0]
        return None

    def tenant(self, tenant_id: int) -> dict[str, Any]:
        found = next((t for t in self.list_tenants() if t["id"] == tenant_id), None)
        if found is None:
            raise UsersError(f"there's no tenant {tenant_id}", 404)
        return found

    def home(self) -> dict[str, Any] | None:
        return next((t for t in self.list_tenants() if t["home"]), None)

    def _name(self, name: str, customer_id: int, tenant_id: int | None = None) -> str:
        name = _clean(name, "a tenant")
        clash = next((t for t in self.list_tenants() if t["customer_id"] == customer_id and t["name"].lower() == name.lower() and t["id"] != tenant_id), None)
        if clash:
            raise UsersError(f"{clash['customer']} already has a tenant named {clash['name']}", 409)
        return name

    def add_tenant(self, name: str, home: bool = False, customer: str | None = None) -> dict[str, Any]:
        """A tenant for `customer`, who is added if new. Left out, it's a customer with the tenant's own name."""
        name, customer = _clean(name, "a tenant"), _clean(customer or name, "a customer")
        if home and self.home():
            raise UsersError("there's already a home tenant", 409)
        known = self.find_customer(customer)
        if known:
            name = self._name(name, known["id"])
        with self.db.begin() as conn:
            of = known["id"] if known else conn.execute(sa.insert(self.customers).values(name=customer, created_at=_now())).inserted_primary_key[0]
            new = conn.execute(sa.insert(self.tenants).values(
                code=secrets.token_hex(6), customer_id=of, name=name, home=home, status=ACTIVE if home else PENDING,
                created_at=_now(), updated_at=_now())).inserted_primary_key[0]
        return self.tenant(new)

    def _change(self, tenant_id: int, **values: Any) -> dict[str, Any]:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.tenants).where(self.tenants.c.id == tenant_id).values(updated_at=_now(), **values))
        return self.tenant(tenant_id)

    def rename_tenant(self, tenant_id: int, name: str) -> dict[str, Any]:
        return self._change(tenant_id, name=self._name(name, self.tenant(tenant_id)["customer_id"], tenant_id))

    def give_to_customer(self, tenant_id: int, customer: str) -> dict[str, Any]:
        """Say which customer a tenant is, by name; a new name is a new customer. Its people and data stay as they are."""
        t, customer = self.tenant(tenant_id), _clean(customer, "a customer")
        if t["home"]:
            raise UsersError("the home tenant stays with your own organization", 409)
        known = self.find_customer(customer)
        if known:
            self._name(t["name"], known["id"], tenant_id)
        if not known or known["id"] != t["customer_id"]:  # a path is one customer's
            self._leave_path(tenant_id)
        return self._change(tenant_id, customer_id=(known or self.add_customer(customer))["id"])

    # -- customers -------------------------------------------------------------------

    def list_customers(self) -> list[dict[str, Any]]:
        """Each customer, your own organization first, with the ids of its tenants."""
        tenants = self.list_tenants()
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.customers).order_by(self.customers.c.name)).mappings().all()
        out = [{**r, "home": any(t["home"] and t["customer_id"] == r["id"] for t in tenants),
                "tenants": [t["id"] for t in tenants if t["customer_id"] == r["id"]]} for r in rows]
        return sorted(out, key=lambda c: not c["home"])

    def customer(self, customer_id: int) -> dict[str, Any]:
        found = next((c for c in self.list_customers() if c["id"] == customer_id), None)
        if found is None:
            raise UsersError(f"there's no customer {customer_id}", 404)
        return found

    def find_customer(self, name: str) -> dict[str, Any] | None:
        return next((c for c in self.list_customers() if c["name"].lower() == name.strip().lower()), None)

    def add_customer(self, name: str) -> dict[str, Any]:
        name = _clean(name, "a customer")
        if self.find_customer(name):
            raise UsersError(f"there's already a customer named {name}", 409)
        with self.db.begin() as conn:
            new = conn.execute(sa.insert(self.customers).values(name=name, created_at=_now())).inserted_primary_key[0]
        return self.customer(new)

    def rename_customer(self, customer_id: int, name: str) -> dict[str, Any]:
        old, name = self.customer(customer_id), _clean(name, "a customer")
        clash = self.find_customer(name)
        if clash and clash["id"] != customer_id:
            raise UsersError(f"there's already a customer named {name}", 409)
        with self.db.begin() as conn:
            conn.execute(sa.update(self.customers).where(self.customers.c.id == customer_id).values(name=name))
            if len(old["tenants"]) == 1:  # its only tenant, if it goes by the customer's name, still does
                conn.execute(sa.update(self.tenants).where(self.tenants.c.id == old["tenants"][0], self.tenants.c.name == old["name"])
                             .values(name=name, updated_at=_now()))
        return self.customer(customer_id)

    def remove_customer(self, customer_id: int) -> dict[str, Any]:
        """Forget a customer that has no tenants, and what it was billed."""
        c = self.customer(customer_id)
        if c["tenants"]:
            raise UsersError(f"{c['name']} still has {len(c['tenants'])} tenant{'s' if len(c['tenants']) != 1 else ''}", 409)
        if self.billing_history(customer_id):
            raise UsersError(f"{c['name']} has been billed; it stays on the list for its record", 409)
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.billing_plans).where(self.billing_plans.c.customer_id == customer_id))
            conn.execute(sa.delete(self.customers).where(self.customers.c.id == customer_id))
        return c

    def pause_tenant(self, tenant_id: int, paused: bool) -> dict[str, Any]:
        t = self.tenant(tenant_id)
        if t["home"]:
            raise UsersError("the home tenant can't be paused", 409)
        if t["status"] == PENDING:
            raise UsersError(f"{t['label']}'s eyetable hasn't been created yet", 409)
        return self._change(tenant_id, status=PAUSED if paused else ACTIVE)

    def allow_addresses(self, tenant_id: int, addresses: list[str]) -> dict[str, Any]:
        """The private "host:port"s the tenant's sources may reach."""
        clean = sorted({a.strip().lower() for a in addresses if a.strip()})
        for a in clean:
            host, _, port = a.rpartition(":")
            if not host or not port.isdigit() or not 0 < int(port) < 65536:
                raise UsersError(f"{a} isn't an address like db-host:5432")
        self.tenant(tenant_id)
        return self._change(tenant_id, allow=clean or None)

    def allow_folders(self, tenant_id: int, folders: list[str]) -> dict[str, Any]:
        """The folders on the server the tenant's file sources may read, with what's in them."""
        from pathlib import Path

        clean = sorted({f.strip().strip('"') for f in folders if f.strip().strip('"')})
        for f in clean:
            path = Path(f)
            if not path.is_absolute() or path == Path(path.anchor):
                raise UsersError(f"{f} isn't a full path to a folder, like C:\\data\\acme (a whole drive can't be given)")
        self.tenant(tenant_id)
        return self._change(tenant_id, folders=clean or None)

    # -- the promotion path (promote.py) ----------------------------------------------

    def path_of(self, tenant_id: int) -> list[dict[str, Any]]:
        """The tenants of the promotion path a tenant is on, first to last; empty if it's on none."""
        all_ = {t["id"]: t for t in self.list_tenants()}
        before = {t["next_id"]: t["id"] for t in all_.values() if t["next_id"]}
        first = tenant_id
        while first in before:
            first = before[first]
        path = []
        while first in all_:
            path.append(all_[first])
            first = all_[first]["next_id"]
        return path if len(path) > 1 else []

    def set_path(self, customer_id: int, tenant_ids: list[int]) -> list[dict[str, Any]]:
        """Make these, in this order, the customer's promotion path. Fewer than two: it has none."""
        self.customer(customer_id)
        theirs = {t["id"]: t for t in self.list_tenants() if t["customer_id"] == customer_id}
        if len(set(tenant_ids)) != len(tenant_ids):
            raise UsersError("each tenant is on the path once")
        if set(tenant_ids) - set(theirs):
            raise UsersError("a promotion path is between one customer's own tenants")
        if len(tenant_ids) == 1:
            raise UsersError("a path needs two tenants or more")
        after = dict(zip(tenant_ids, tenant_ids[1:]))
        with self.db.begin() as conn:
            for t in theirs:
                conn.execute(sa.update(self.tenants).where(self.tenants.c.id == t).values(next_id=after.get(t)))
        return self.path_of(tenant_ids[0]) if tenant_ids else []

    def _leave_path(self, tenant_id: int) -> None:
        """Take a tenant off its path; the ones either side of it aren't joined up."""
        with self.db.begin() as conn:
            conn.execute(sa.update(self.tenants).where(sa.or_(self.tenants.c.id == tenant_id, self.tenants.c.next_id == tenant_id)).values(next_id=None))

    def remove_tenant(self, tenant_id: int) -> dict[str, Any]:
        """Forget a tenant that has no database and no people. One that has data is only ever paused.
        Its customer stays."""
        t = self.tenant(tenant_id)
        if t["status"] != PENDING:
            raise UsersError(f"{t['label']} has data; pause it instead", 409)
        if t["users"]:
            raise UsersError(f"{t['label']} still has {t['users']} user{'s' if t['users'] != 1 else ''}; move or remove them first", 409)
        self._leave_path(tenant_id)
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.tenants).where(self.tenants.c.id == tenant_id))
        return t

    def set_logins(self, tenant_id: int, logins: dict[str, str], key: str) -> dict[str, Any]:
        """The tenant's database is ready: keep its logins and key, encrypted, and switch it on."""
        return self._change(tenant_id, status=ACTIVE, secret_key=encrypt_secret(key, self.secret_key),
                            logins={k: encrypt_secret(v, self.secret_key) for k, v in logins.items()})

    def open_tenant(self, tenant_id: int) -> tuple[dict[str, str], str]:
        """(its database logins, its encryption key), decrypted: for starting its eyetable."""
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.tenants.c.logins, self.tenants.c.secret_key).where(
                self.tenants.c.id == tenant_id)).one()
        if not row.logins or not row.secret_key:
            raise UsersError("this tenant has no database yet", 409)
        opened = decrypt_secrets({"logins": row.logins, "key": row.secret_key}, self.secret_key)
        return opened["logins"], opened["key"]

    # -- billing (billing.py) --------------------------------------------------------

    def billing_plan(self, customer_id: int) -> dict[str, Any]:
        p = self.billing_plans
        with self.db.connect() as conn:
            row = conn.execute(sa.select(p).where(p.c.customer_id == customer_id)).mappings().first()
        return dict(row) if row else {**billing.DEFAULTS, "customer_id": customer_id, "cancelled_at": None, "cancelled_by": None, "last_day": None}

    def save_billing_plan(self, customer_id: int, **values: Any) -> dict[str, Any]:
        """Change some of a customer's billing. New prices count for the current month too, but not for one that's over."""
        if self.customer(customer_id)["home"]:
            raise UsersError("your own organization isn't billed", 409)
        p, m = self.billing_plans, self.billing_months
        new = {**self.billing_plan(customer_id), **values, "updated_at": _now()}
        prices = {k: new[k] for k in ("base_cents", "included", "extra_cents")}
        with self.db.begin() as conn:
            if not conn.execute(sa.update(p).where(p.c.customer_id == customer_id).values(**values, updated_at=new["updated_at"])).rowcount:
                conn.execute(sa.insert(p).values(**new))
            conn.execute(sa.update(m).where(m.c.customer_id == customer_id, m.c.month == billing.month_of(billing.today())).values(**prices))
        return new

    def count_sources(self, customer_id: int, sources: int) -> None:
        """They have this many sources connected now: the month keeps the most it has seen."""
        m, plan, month = self.billing_months, self.billing_plan(customer_id), billing.month_of(billing.today())
        this = sa.and_(m.c.customer_id == customer_id, m.c.month == month)
        with self.db.begin() as conn:
            seen = conn.execute(sa.select(m.c.sources).where(this)).scalar()
            if seen is None:
                conn.execute(sa.insert(m).values(customer_id=customer_id, month=month, sources=sources,
                                                 **{k: plan[k] for k in ("base_cents", "included", "extra_cents")}))
            elif sources > seen:
                conn.execute(sa.update(m).where(this).values(sources=sources))

    def billing_history(self, customer_id: int) -> list[dict[str, Any]]:
        m = self.billing_months
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sa.select(m).where(m.c.customer_id == customer_id).order_by(m.c.month.desc())).mappings()]

    # -- people --------------------------------------------------------------------

    def account(self, email: str) -> str | None:
        """"admin", MEMBER, or None for someone who isn't in the directory; disabled or not."""
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.users.c.role).where(self.users.c.email == email)).scalar()

    def may_sign_in(self, email: str) -> str | None:
        """The same, but None for someone who is disabled."""
        return super().get_user_role(email.strip().lower())

    def roles_of(self, email: str) -> dict[int, str]:
        """{tenant: role} for each tenant someone has been given, disabled or not. A super admin has none."""
        m = self.members.c
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(m.tenant_id, m.role).where(m.email == email.strip().lower())).all()
        return {r.tenant_id: r.role for r in rows}

    def tenants_of(self, email: str) -> list[dict[str, Any]]:
        """The tenants someone has been given, as list_tenants has them."""
        mine = self.roles_of(email)
        return [t for t in self.list_tenants() if t["id"] in mine]

    def all_members(self) -> dict[str, dict[int, str]]:
        """{email: {tenant: role}} of everyone."""
        out: dict[str, dict[int, str]] = {}
        with self.db.connect() as conn:
            for m in conn.execute(sa.select(self.members)):
                out.setdefault(m.email, {})[m.tenant_id] = m.role
        return out

    def get_user_role(self, email: str) -> str | None:
        """As signing in needs it, before there's a tenant: a member's role where they'd land. None: may not sign in."""
        role = self.may_sign_in(email)
        if role is None or role == "admin":
            return role
        first = landing(self.tenants_of(email))
        return self.roles_of(email)[first["id"]] if first else MEMBER

    def copy_user(self, row: dict[str, Any], tenant_ids: list[int]) -> None:
        """Someone from an eyetable's own users table, password and all (setting up tenants). Which data
        they saw there holds in the home tenant only: tags are each tenant's own."""
        admin, home = row["role"] == "admin", (self.home() or {}).get("id")
        values = {c.name: row.get(c.name) for c in self.users.columns if c.name not in ("role", "access")}
        with self.db.begin() as conn:
            conn.execute(sa.insert(self.users).values(**values, role="admin" if admin else MEMBER))
            for t in [] if admin else tenant_ids:
                conn.execute(sa.insert(self.members).values(email=row["email"], tenant_id=t, role=row["role"],
                                                            access=row.get("access") if t == home else None, created_at=_now(), updated_at=_now()))

    def assign(self, email: str, roles: dict[int, str]) -> list[int]:
        """Give someone exactly these tenants, with a role in each; the ones taken away are returned. Which
        data they see stays as it was where they stay, and is nothing yet (for some roles) where they're new."""
        email = email.strip().lower()
        if not self.knows(email):
            raise UsersError(f"{email} isn't a user", 404)
        if self.account(email) == "admin":
            raise UsersError(f"{email} is a super admin, who has every tenant", 409)
        if not roles:
            raise UsersError("choose at least one tenant, or remove them as a user instead")
        for tenant_id, role in roles.items():
            self.tenant(tenant_id)
            if role not in TENANT_ROLES:
                raise UsersError("a role in a tenant is power user, developer or read-only")
        had, m = self.roles_of(email), self.members
        with self.db.begin() as conn:
            conn.execute(sa.delete(m).where(m.c.email == email, m.c.tenant_id.not_in(list(roles))))
            for tenant_id, role in roles.items():
                if tenant_id not in had:
                    conn.execute(sa.insert(m).values(email=email, tenant_id=tenant_id, role=role, created_at=_now(), updated_at=_now()))
                elif had[tenant_id] != role:
                    conn.execute(sa.update(m).where(m.c.email == email, m.c.tenant_id == tenant_id).values(role=role, updated_at=_now()))
        return sorted(set(had) - set(roles))

    # -- API tokens ----------------------------------------------------------------

    def add_token(self, tenant_id: int, name: str, role: str, by: str | None = None) -> str:
        """A new token for a tenant's scripts and webhooks. Only its hash is kept."""
        name = (name or "").strip()
        if not name or len(name) > 80:
            raise UsersError("give the token a name of 1 to 80 characters, for what it's used for")
        if role not in TENANT_ROLES:
            raise UsersError("a token's role is power user, developer or read-only")
        self.tenant(tenant_id)
        token = TOKEN_PREFIX + secrets.token_urlsafe(32)
        with self.db.begin() as conn:
            conn.execute(sa.insert(self.api_tokens).values(tenant_id=tenant_id, name=name, role=role, token_hash=_hash(token),
                                                           created_at=_now(), created_by=by))
        return token

    def list_tokens(self, tenant_id: int) -> list[dict[str, Any]]:
        t = self.api_tokens.c
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(t.id, t.name, t.role, t.created_at, t.created_by).where(
                t.tenant_id == tenant_id).order_by(t.id)).mappings().all()
        return [dict(r) for r in rows]

    def remove_token(self, tenant_id: int, token_id: int) -> None:
        with self.db.begin() as conn:
            gone = conn.execute(sa.delete(self.api_tokens).where(
                self.api_tokens.c.id == token_id, self.api_tokens.c.tenant_id == tenant_id)).rowcount
        if not gone:
            raise UsersError("there's no such token", 404)

    def check_token(self, token: str) -> dict[str, Any] | None:
        """{"tenant_id", "role", "name"} of an API token, or None."""
        if not token.startswith(TOKEN_PREFIX):
            return None
        t = self.api_tokens.c
        with self.db.connect() as conn:
            row = conn.execute(sa.select(t.tenant_id, t.role, t.name).where(t.token_hash == _hash(token))).mappings().first()
        return dict(row) if row else None


def landing(tenants: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Where someone with these tenants starts: the first that's running."""
    return next((t for t in tenants if t["status"] == ACTIVE), tenants[0] if tenants else None)


class TenantPeople:
    """One tenant's people (and the super admins), as its own eyetable sees them: everyone else in the
    directory isn't there. Has what users.Directory and signin.SignIn use of a store."""

    def __init__(self, control: Control, tenant_id: int):
        self.control = control
        self.tenant_id = tenant_id

    def _member(self, email: str) -> dict[str, Any] | None:
        """Their row in this tenant."""
        m = self.control.members
        with self.control.db.connect() as conn:
            row = conn.execute(sa.select(m).where(m.c.email == email, m.c.tenant_id == self.tenant_id)).mappings().first()
        return dict(row) if row else None

    def _here(self, email: str) -> bool:
        return self.control.account(email) == "admin" or self._member(email) is not None

    def _only_here(self, email: str) -> None:
        if not self._here(email):
            raise UsersError(f"{email} isn't a user", 404)

    def knows(self, email: str) -> bool:
        return self.control.knows(email)  # anyone in the directory: a list in .env doesn't let them in here

    def count_users(self) -> int:
        return len(self.list_users())

    def list_users(self) -> list[dict[str, Any]]:
        m = self.control.members
        with self.control.db.connect() as conn:
            here = {r["email"]: r for r in conn.execute(sa.select(m).where(m.c.tenant_id == self.tenant_id)).mappings()}
        return [u if u["role"] == "admin" else {**u, "role": here[u["email"]]["role"], "access": here[u["email"]]["access"]}
                for u in self.control.list_users() if u["role"] == "admin" or u["email"] in here]

    def get_user_role(self, email: str) -> str | None:
        account = self.control.may_sign_in(email)  # None: disabled, or not there
        if account is None or account == "admin":
            return account
        member = self._member(email)
        return member["role"] if member else None

    def get_user_access(self, email: str) -> dict[str, Any] | None:
        member = self._member(email)
        return member["access"] if member else None

    def save_user(self, email: str, role: str, customer_ids: list[int] | None, name: str | None = None,
                  access: dict[str, Any] | None = None) -> None:
        """Someone's role and what they see in this tenant only. Someone who has other tenants keeps them, unless
        they're made a super admin, who has them all."""
        now, users, m = _now(), self.control.users, self.control.members
        account, member = self.control.account(email), self._member(email)
        values: dict[str, Any] = {"role": "admin" if role == "admin" else MEMBER, "updated_at": now, **({"name": name} if name else {})}
        mine: dict[str, Any] = {"role": role, "updated_at": now, **({"access": access} if access is not None else {})}
        with self.control.db.begin() as conn:
            if account:
                conn.execute(sa.update(users).where(users.c.email == email).values(**values))
            else:
                conn.execute(sa.insert(users).values(email=email, created_at=now, **values))
            if role == "admin":
                conn.execute(sa.delete(m).where(m.c.email == email))
            elif member:
                conn.execute(sa.update(m).where(m.c.email == email, m.c.tenant_id == self.tenant_id).values(**mine))
            else:
                conn.execute(sa.insert(m).values(email=email, tenant_id=self.tenant_id, created_at=now, **mine))

    def delete_user(self, email: str) -> None:
        """Take this tenant from them. If it was their only one (or they're a super admin), they're gone altogether."""
        self._only_here(email)
        c = self.control
        with c.db.begin() as conn:
            conn.execute(sa.delete(c.members).where(c.members.c.email == email, c.members.c.tenant_id == self.tenant_id))
            if conn.execute(sa.select(c.members.c.tenant_id).where(c.members.c.email == email)).first() is None:
                conn.execute(sa.delete(c.password_resets).where(c.password_resets.c.email == email))
                conn.execute(sa.delete(c.users).where(c.users.c.email == email))

    def set_user_disabled(self, email: str, disabled: bool) -> None:
        self._only_here(email)
        self.control.set_user_disabled(email, disabled)

    def get_password(self, email: str) -> dict[str, Any] | None:
        return self.control.get_password(email) if self._here(email) else None

    def set_password(self, email: str, password_hash: str | None, must_change: bool) -> None:
        self._only_here(email)
        self.control.set_password(email, password_hash, must_change)

    def touch_sign_in(self, email: str, provider: str, name: str | None) -> None:
        if self._here(email):
            self.control.touch_sign_in(email, provider, name)

    # Which customer has which tenant is the directory's (control.customers); a tenant's eyetable has none of its own.
    def list_customers(self) -> list[dict[str, Any]]:
        return []

    def customer_members(self) -> dict[int, list[str]]:
        return {}

    def user_customer_ids(self, email: str) -> list[int]:
        return []
