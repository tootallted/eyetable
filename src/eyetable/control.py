"""The server's shared directory, when it serves several tenants: the tenants, the people who may sign
in and which tenant each belongs to, and the tenants' API tokens. No tenant's data is in it.

It's a database of its own (EYETABLE_CONTROL_DATABASE_URL), which only the server's sign-in and the
super admins' pages use. Without that setting there's one eyetable, for one organization, and
everyone is in its own database, as before.

  * A tenant has a database, database logins and an encryption key of its own (provision.py). The
    logins' passwords and the key are kept here, encrypted with EYETABLE_SECRET_KEY.
  * The home tenant is the eyetable that was there first: its data stays in EYETABLE_DATABASE_URL.
  * Each person belongs to one tenant. A super admin belongs to none, and can look at any.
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


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Control(PeopleTables):
    def __init__(self, url: str, secret_key: str | None):
        self.db = sa.create_engine(url, pool_pre_ping=True)
        self.secret_key = secret_key
        self.metadata = sa.MetaData()
        make_people_tables(self, UTCDateTime)
        self.users.append_column(sa.Column("tenant_id", sa.Integer, index=True))  # none: a super admin
        self.tenants = sa.Table(
            "tenants",
            self.metadata,
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("code", sa.String(16), nullable=False, unique=True),  # in its own web addresses: says nothing about who it is
            sa.Column("name", sa.String(80), nullable=False, unique=True),
            sa.Column("home", sa.Boolean, nullable=False),
            sa.Column("status", sa.String(16), nullable=False),  # pending (no database yet), active or paused
            sa.Column("logins", sa.JSON(none_as_null=True)),  # {"main", "reader", "limited", "author"}: encrypted URLs
            sa.Column("secret_key", sa.Text),  # what its stored secrets are encrypted with, itself encrypted
            sa.Column("allow", sa.JSON(none_as_null=True)),  # private "host:port"s its sources may reach (network.Guard)
            sa.Column("created_at", UTCDateTime(), nullable=False),
            sa.Column("updated_at", UTCDateTime(), nullable=False),
        )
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
        # What each tenant is billed (billing.py); no row: the defaults
        self.billing_plans = sa.Table(
            "billing_plans",
            self.metadata,
            sa.Column("tenant_id", sa.Integer, primary_key=True, autoincrement=False),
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
            sa.Column("tenant_id", sa.Integer, primary_key=True, autoincrement=False),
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
        self.metadata.create_all(self.db)

    def get_state(self, name: str) -> str | None:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.server_state.c.value).where(self.server_state.c.name == name)).scalar()

    def set_state(self, name: str, value: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.server_state).where(self.server_state.c.name == name))
            conn.execute(sa.insert(self.server_state).values(name=name, value=value, updated_at=_now()))

    # -- tenants -------------------------------------------------------------------

    def list_tenants(self) -> list[dict[str, Any]]:
        """Each tenant, home first, without its logins or key."""
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.tenants).order_by(self.tenants.c.home.desc(), self.tenants.c.name)).mappings().all()
            counts = dict(conn.execute(sa.select(self.users.c.tenant_id, sa.func.count()).group_by(self.users.c.tenant_id)).all())
        return [{**{k: r[k] for k in ("id", "code", "name", "home", "status", "created_at", "updated_at")},
                 "allow": r["allow"] or [], "users": counts.get(r["id"], 0)} for r in rows]

    def tenant(self, tenant_id: int) -> dict[str, Any]:
        found = next((t for t in self.list_tenants() if t["id"] == tenant_id), None)
        if found is None:
            raise UsersError(f"there's no tenant {tenant_id}", 404)
        return found

    def home(self) -> dict[str, Any] | None:
        return next((t for t in self.list_tenants() if t["home"]), None)

    def _name(self, name: str, tenant_id: int | None = None) -> str:
        name = (name or "").strip()
        if not name or len(name) > 80:
            raise UsersError("a tenant needs a name of 1 to 80 characters")
        if any(t["name"].lower() == name.lower() and t["id"] != tenant_id for t in self.list_tenants()):
            raise UsersError(f"there's already a tenant named {name}", 409)
        return name

    def add_tenant(self, name: str, home: bool = False) -> dict[str, Any]:
        name = self._name(name)
        if home and self.home():
            raise UsersError("there's already a home tenant", 409)
        with self.db.begin() as conn:
            new = conn.execute(sa.insert(self.tenants).values(
                code=secrets.token_hex(6), name=name, home=home, status=ACTIVE if home else PENDING,
                created_at=_now(), updated_at=_now())).inserted_primary_key[0]
        return self.tenant(new)

    def _change(self, tenant_id: int, **values: Any) -> dict[str, Any]:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.tenants).where(self.tenants.c.id == tenant_id).values(updated_at=_now(), **values))
        return self.tenant(tenant_id)

    def rename_tenant(self, tenant_id: int, name: str) -> dict[str, Any]:
        self.tenant(tenant_id)
        return self._change(tenant_id, name=self._name(name, tenant_id))

    def pause_tenant(self, tenant_id: int, paused: bool) -> dict[str, Any]:
        t = self.tenant(tenant_id)
        if t["home"]:
            raise UsersError("the home tenant can't be paused", 409)
        if t["status"] == PENDING:
            raise UsersError(f"{t['name']}'s eyetable hasn't been created yet", 409)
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

    def remove_tenant(self, tenant_id: int) -> dict[str, Any]:
        """Forget a tenant that has no database and no people. One that has data is only ever paused."""
        t = self.tenant(tenant_id)
        if t["status"] != PENDING:
            raise UsersError(f"{t['name']} has data; pause it instead", 409)
        if t["users"]:
            raise UsersError(f"{t['name']} still has {t['users']} user{'s' if t['users'] != 1 else ''}; move or remove them first", 409)
        with self.db.begin() as conn:
            for table in (self.billing_plans, self.billing_months):
                conn.execute(sa.delete(table).where(table.c.tenant_id == tenant_id))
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

    def billing_plan(self, tenant_id: int) -> dict[str, Any]:
        p = self.billing_plans
        with self.db.connect() as conn:
            row = conn.execute(sa.select(p).where(p.c.tenant_id == tenant_id)).mappings().first()
        return dict(row) if row else {**billing.DEFAULTS, "tenant_id": tenant_id, "cancelled_at": None, "cancelled_by": None, "last_day": None}

    def save_billing_plan(self, tenant_id: int, **values: Any) -> dict[str, Any]:
        """Change some of a tenant's billing. New prices count for the current month too, but not for one that's over."""
        t = self.tenant(tenant_id)
        if t["home"]:
            raise UsersError("the home tenant isn't billed", 409)
        p, m = self.billing_plans, self.billing_months
        new = {**self.billing_plan(tenant_id), **values, "updated_at": _now()}
        prices = {k: new[k] for k in ("base_cents", "included", "extra_cents")}
        with self.db.begin() as conn:
            if not conn.execute(sa.update(p).where(p.c.tenant_id == tenant_id).values(**values, updated_at=new["updated_at"])).rowcount:
                conn.execute(sa.insert(p).values(**new))
            conn.execute(sa.update(m).where(m.c.tenant_id == tenant_id, m.c.month == billing.month_of(billing.today())).values(**prices))
        return new

    def count_sources(self, tenant_id: int, sources: int) -> None:
        """They have this many sources connected now: the month keeps the most it has seen."""
        m, plan, month = self.billing_months, self.billing_plan(tenant_id), billing.month_of(billing.today())
        this = sa.and_(m.c.tenant_id == tenant_id, m.c.month == month)
        with self.db.begin() as conn:
            seen = conn.execute(sa.select(m.c.sources).where(this)).scalar()
            if seen is None:
                conn.execute(sa.insert(m).values(tenant_id=tenant_id, month=month, sources=sources,
                                                 **{k: plan[k] for k in ("base_cents", "included", "extra_cents")}))
            elif sources > seen:
                conn.execute(sa.update(m).where(this).values(sources=sources))

    def billing_history(self, tenant_id: int) -> list[dict[str, Any]]:
        m = self.billing_months
        with self.db.connect() as conn:
            return [dict(r) for r in conn.execute(sa.select(m).where(m.c.tenant_id == tenant_id).order_by(m.c.month.desc())).mappings()]

    # -- people --------------------------------------------------------------------

    def place_of(self, email: str) -> tuple[str, int | None] | None:
        """(role, tenant) of someone who may sign in, or None. A super admin's tenant is None."""
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.users.c.role, self.users.c.tenant_id, self.users.c.disabled).where(
                self.users.c.email == email.strip().lower())).first()
        return (row.role, None if row.role == "admin" else row.tenant_id) if row and not row.disabled else None

    def copy_user(self, row: dict[str, Any], tenant_id: int | None) -> None:
        """Someone from an eyetable's own users table, password and all (setting up tenants)."""
        values = {c.name: row.get(c.name) for c in self.users.columns if c.name != "tenant_id"}
        with self.db.begin() as conn:
            conn.execute(sa.insert(self.users).values(**values, tenant_id=None if row["role"] == "admin" else tenant_id))

    def move_user(self, email: str, tenant_id: int) -> None:
        """Put someone in another tenant. What they see there is chosen afresh: tags are each tenant's own."""
        email = email.strip().lower()
        self.tenant(tenant_id)
        place = self._place(email)
        if place is None:
            raise UsersError(f"{email} isn't a user", 404)
        if place[0] == "admin":
            raise UsersError(f"{email} is a super admin, who belongs to no tenant", 409)
        if place[1] != tenant_id:
            with self.db.begin() as conn:
                conn.execute(sa.update(self.users).where(self.users.c.email == email).values(
                    tenant_id=tenant_id, access=None, updated_at=_now()))

    def _place(self, email: str) -> tuple[str, int | None] | None:
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.users.c.role, self.users.c.tenant_id).where(self.users.c.email == email)).first()
        return tuple(row) if row else None

    # -- API tokens ----------------------------------------------------------------

    def add_token(self, tenant_id: int, name: str, role: str, by: str | None = None) -> str:
        """A new token for a tenant's scripts and webhooks. Only its hash is kept."""
        name = (name or "").strip()
        if not name or len(name) > 80:
            raise UsersError("give the token a name of 1 to 80 characters, for what it's used for")
        if role not in ("power", "operator", "reader"):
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


class TenantPeople:
    """One tenant's people (and the super admins), as its own eyetable sees them: everyone else in the
    directory isn't there. Has what users.Directory and signin.SignIn use of a store."""

    def __init__(self, control: Control, tenant_id: int):
        self.control = control
        self.tenant_id = tenant_id

    def _here(self, email: str) -> bool:
        place = self.control._place(email)
        return place is not None and (place[0] == "admin" or place[1] == self.tenant_id)

    def _only_here(self, email: str) -> None:
        if not self._here(email):
            raise UsersError(f"{email} isn't a user", 404)

    def knows(self, email: str) -> bool:
        return self.control.knows(email)  # anyone in the directory: a list in .env doesn't let them in here

    def count_users(self) -> int:
        return len(self.list_users())

    def list_users(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in u.items() if k != "tenant_id"} for u in self.control.list_users()
                if u["role"] == "admin" or u["tenant_id"] == self.tenant_id]

    def get_user_role(self, email: str) -> str | None:
        return self.control.get_user_role(email) if self._here(email) else None

    def get_user_access(self, email: str) -> dict[str, Any] | None:
        return self.control.get_user_access(email) if self._here(email) else None

    def save_user(self, email: str, role: str, customer_ids: list[int] | None, name: str | None = None,
                  access: dict[str, Any] | None = None) -> None:
        now = _now()
        values: dict[str, Any] = {"role": role, "updated_at": now}
        if name:
            values["name"] = name
        if access is not None:
            values["access"] = access
        place = self.control._place(email)
        if place and not self._here(email):
            other = self.control.tenant(place[1])["name"] if place[1] is not None else "no tenant"
            raise UsersError(f"{email} already belongs to {other}, and a person belongs to one tenant; move them instead", 409)
        # a super admin belongs to no tenant; one who no longer is one, to the tenant this was done in
        values["tenant_id"] = None if role == "admin" else self.tenant_id
        users = self.control.users
        with self.control.db.begin() as conn:
            if place:
                conn.execute(sa.update(users).where(users.c.email == email).values(**values))
            else:
                conn.execute(sa.insert(users).values(email=email, created_at=now, **values))

    def delete_user(self, email: str) -> None:
        self._only_here(email)
        with self.control.db.begin() as conn:
            conn.execute(sa.delete(self.control.password_resets).where(self.control.password_resets.c.email == email))
            conn.execute(sa.delete(self.control.users).where(self.control.users.c.email == email))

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

    # The older "customers" are the tenants now (control.tenants); each eyetable sees only its own.
    def list_customers(self) -> list[dict[str, Any]]:
        return []

    def customer_members(self) -> dict[int, list[str]]:
        return {}

    def user_customer_ids(self, email: str) -> list[int]:
        return []
