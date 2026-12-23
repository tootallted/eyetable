"""The tables of the people who may sign in: users, their passwords, and customers.

They're in eyetable's own database (store.CoreStore) when it serves one organization, and in the
server's shared directory (control.Control) when it serves several tenants.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import sqlalchemy as sa


def _now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def make_people_tables(store: Any, when: Any) -> None:
    """Describe the tables on store.metadata, as store.users and so on. `when` is the type of a UTC time."""
    # Who may sign in, with which role, and the customers they belong to (see users.py).
    store.users = sa.Table(
        "users",
        store.metadata,
        sa.Column("email", sa.String(254), primary_key=True),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("name", sa.Text),
        sa.Column("created_at", when(), nullable=False),
        sa.Column("updated_at", when(), nullable=False),
        sa.Column("last_sign_in_at", when()),
        sa.Column("last_provider", sa.String(16)),
        sa.Column("disabled", sa.Boolean),  # true: may not sign in for now (empty means enabled)
        sa.Column("password_hash", sa.Text),  # scrypt (passwords.py); none: Google / Microsoft only
        sa.Column("must_change_password", sa.Boolean),  # a temporary password: choose your own first
        sa.Column("password_set_at", when()),
        sa.Column("access", sa.JSON(none_as_null=True)),  # which data they see (access.py); empty: nothing yet
    )
    # One-time password reset links (passwords.py): only each token's SHA-256 is kept.
    store.password_resets = sa.Table(
        "password_resets",
        store.metadata,
        sa.Column("token_hash", sa.String(64), primary_key=True),
        sa.Column("email", sa.String(254), nullable=False),
        sa.Column("expires_at", when(), nullable=False),
        sa.Column("used_at", when()),
    )


def make_customer_tables(store: Any, when: Any) -> None:
    store.customers = sa.Table(
        "customers",
        store.metadata,
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("name", sa.String(80), nullable=False, unique=True),
        sa.Column("created_at", when(), nullable=False),
    )
    store.user_customers = sa.Table(
        "user_customers",
        store.metadata,
        sa.Column("email", sa.String(254), primary_key=True),
        sa.Column("customer_id", sa.Integer, primary_key=True),
    )


class PeopleTables:
    """What's read and written in them; mixed into the store that has them (its `db`)."""

    def list_users(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.users).order_by(self.users.c.email)).mappings().all()
        return [dict(r) for r in rows]

    def count_users(self) -> int:
        with self.db.connect() as conn:
            return conn.execute(sa.select(sa.func.count()).select_from(self.users)).scalar_one()

    def knows(self, email: str) -> bool:
        """Whether they're in the table at all, disabled or not."""
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.users.c.email).where(self.users.c.email == email)).first() is not None

    def get_user_role(self, email: str) -> str | None:
        """The user's role; None for someone who isn't a user, or is disabled for now."""
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.users.c.role, self.users.c.disabled).where(self.users.c.email == email)).first()
        return row.role if row and not row.disabled else None

    def get_password(self, email: str) -> dict[str, Any] | None:
        """The user's password hash, whether it's temporary, when it was set, and whether they're
        disabled; None for someone who isn't a user."""
        with self.db.connect() as conn:
            row = conn.execute(sa.select(self.users.c.password_hash, self.users.c.must_change_password,
                                         self.users.c.password_set_at, self.users.c.disabled, self.users.c.name)
                               .where(self.users.c.email == email)).mappings().first()
        return dict(row) if row else None

    def set_password(self, email: str, password_hash: str | None, must_change: bool) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.users).where(self.users.c.email == email).values(
                password_hash=password_hash, must_change_password=must_change, password_set_at=_now(), updated_at=_now()))
            # a new password ends the reset links sent before it
            conn.execute(sa.delete(self.password_resets).where(self.password_resets.c.email == email))

    def add_password_reset(self, token_hash: str, email: str, expires_at: dt.datetime) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.password_resets).where(self.password_resets.c.expires_at < _now()))
            conn.execute(sa.insert(self.password_resets).values(token_hash=token_hash, email=email, expires_at=expires_at))

    def use_password_reset(self, token_hash: str) -> str | None:
        """The email a reset token is for, marking it used; None if it's unknown, used or expired."""
        with self.db.begin() as conn:
            row = conn.execute(sa.select(self.password_resets).where(
                self.password_resets.c.token_hash == token_hash)).mappings().first()
            if not row or row["used_at"] is not None or row["expires_at"] < _now():
                return None
            done = conn.execute(sa.update(self.password_resets).where(
                self.password_resets.c.token_hash == token_hash, self.password_resets.c.used_at.is_(None))
                .values(used_at=_now())).rowcount
            return row["email"] if done == 1 else None

    def set_user_disabled(self, email: str, disabled: bool) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.update(self.users).where(self.users.c.email == email).values(disabled=disabled, updated_at=_now()))

    def get_user_access(self, email: str) -> dict[str, Any] | None:
        with self.db.connect() as conn:
            return conn.execute(sa.select(self.users.c.access).where(self.users.c.email == email)).scalar()

    def save_user(self, email: str, role: str, customer_ids: list[int] | None, name: str | None = None,
                  access: dict[str, Any] | None = None) -> None:
        """Add or change a user; `customer_ids` replaces their customers (None: none listed), and
        `access` which data they see (None: as it was; nothing for a new user)."""
        now = _now()
        with self.db.begin() as conn:
            old = conn.execute(sa.select(self.users).where(self.users.c.email == email)).mappings().first()
            values = {"role": role, "updated_at": now}
            if name:
                values["name"] = name
            if access is not None:
                values["access"] = access
            if old:
                conn.execute(sa.update(self.users).where(self.users.c.email == email).values(**values))
            else:
                conn.execute(sa.insert(self.users).values(email=email, created_at=now, **values))
            conn.execute(sa.delete(self.user_customers).where(self.user_customers.c.email == email))
            if customer_ids:
                conn.execute(sa.insert(self.user_customers), [{"email": email, "customer_id": c} for c in customer_ids])

    def delete_user(self, email: str) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.user_customers).where(self.user_customers.c.email == email))
            conn.execute(sa.delete(self.users).where(self.users.c.email == email))

    def touch_sign_in(self, email: str, provider: str, name: str | None) -> None:
        values: dict[str, Any] = {"last_sign_in_at": _now(), "last_provider": provider}
        if name:
            values["name"] = name
        with self.db.begin() as conn:
            conn.execute(sa.update(self.users).where(self.users.c.email == email).values(**values))

    def user_customer_ids(self, email: str) -> list[int]:
        with self.db.connect() as conn:
            return sorted(conn.execute(sa.select(self.user_customers.c.customer_id).where(
                self.user_customers.c.email == email)).scalars())

    def customer_members(self) -> dict[int, list[str]]:
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.user_customers)).all()
        out: dict[int, list[str]] = {}
        for r in rows:
            out.setdefault(r.customer_id, []).append(r.email)
        return out

    def list_customers(self) -> list[dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(sa.select(self.customers).order_by(self.customers.c.name)).mappings().all()
        return [dict(r) for r in rows]

    def save_customer(self, name: str, customer_id: int | None = None) -> int:
        with self.db.begin() as conn:
            if customer_id is None:
                return conn.execute(sa.insert(self.customers).values(name=name, created_at=_now())).inserted_primary_key[0]
            conn.execute(sa.update(self.customers).where(self.customers.c.id == customer_id).values(name=name))
            return customer_id

    def delete_customer(self, customer_id: int) -> None:
        with self.db.begin() as conn:
            conn.execute(sa.delete(self.user_customers).where(self.user_customers.c.customer_id == customer_id))
            conn.execute(sa.delete(self.customers).where(self.customers.c.id == customer_id))
