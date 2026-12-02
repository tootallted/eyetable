"""Who may use eyetable, with what role, and for which customers.

People sign in to the source management page with a Google or Microsoft account (signin.py);
only addresses in eyetable.users get in. Each has one role:

  * admin     everything, including the admin page (users and customers)
  * operator  everything else: load data, change sources, groups, destinations, views
  * reader    look and query only: nothing they do changes anything

Customers are kept in eyetable.customers; eyetable.user_customers says which customers each
user belongs to. An admin belongs to every customer, without being listed. The API token is
an admin too (for scripts, and to get in when no one can sign in).

The first admin is added with `eyetable users add you@example.com --role admin`, or on the
admin page while connected with the API token.
"""

from __future__ import annotations

import re
from typing import Any

from eyetable.store import CoreStore

ROLES = ("admin", "operator", "reader")
EMAIL = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\".]{2,}$")

# What a reader may still send (all reads; nothing here changes anything)
READER_POSTS = {"/api/query", "/api/objects/kind", "/api/schedule/preview", "/api/session"}


class UsersError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def clean_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not EMAIL.match(email) or len(email) > 254:
        raise UsersError(f"{email or 'that'} isn't an email address")
    return email


# a model query reads only (POST /api/models/<name>/query)
READER_POST_PATTERNS = (re.compile(r"^/api/models/[^/]+/query$"),)


def allowed_for(role: str | None, method: str, path: str) -> str | None:
    """Why a request isn't allowed for a role, or None if it is."""
    if path.startswith("/api/admin"):
        return None if role == "admin" else "only admins can manage users and customers"
    if role == "reader" and method not in ("GET", "HEAD", "OPTIONS") and path not in READER_POSTS \
            and not any(p.match(path) for p in READER_POST_PATTERNS):
        return "a reader can look and query but not change anything; ask an admin for the operator role"
    return None


class Directory:
    """The users, their roles and customers (eyetable.users, customers, user_customers)."""

    def __init__(self, store: CoreStore):
        self.store = store

    # -- reading -------------------------------------------------------------------

    def role_of(self, email: str) -> str | None:
        return self.store.get_user_role(email.strip().lower())

    def any_users(self) -> bool:
        return self.store.count_users() > 0

    def customers(self) -> list[dict[str, Any]]:
        members = self.store.customer_members()
        admins = [u["email"] for u in self.store.list_users() if u["role"] == "admin"]
        return [{**c, "members": sorted(set(members.get(c["id"], [])) | set(admins))} for c in self.store.list_customers()]

    def users(self) -> list[dict[str, Any]]:
        everyone = self.store.list_customers()
        out = []
        for u in self.store.list_users():
            listed = self.store.user_customer_ids(u["email"])
            all_ = u["role"] == "admin"
            from eyetable.passwords import describe

            public = {k: v for k, v in u.items() if k not in ("password_hash", "must_change_password")}  # never the hash
            out.append({**public, "password": describe(u), "disabled": bool(u.get("disabled")), "all_customers": all_,
                        "customers": [c["id"] for c in everyone] if all_ else listed})
        return out

    def user(self, email: str) -> dict[str, Any] | None:
        email = email.strip().lower()
        return next((u for u in self.users() if u["email"] == email), None)

    # -- changing ------------------------------------------------------------------

    def save_user(self, email: str, role: str, customer_ids: list[int] | None = None, name: str | None = None) -> dict:
        email = clean_email(email)
        role = (role or "").strip().lower()
        if role not in ROLES:
            raise UsersError(f"the role is one of {', '.join(ROLES)}")
        if role != "admin" and self.role_of(email) == "admin" and self._admins() == [email]:
            raise UsersError(f"{email} is the only admin; make someone else an admin first", 409)
        known = {c["id"] for c in self.store.list_customers()}
        ids = sorted(set(customer_ids or []))
        unknown = [i for i in ids if i not in known]
        if unknown:
            raise UsersError(f"no customer with id {', '.join(map(str, unknown))}", 404)
        self.store.save_user(email, role, None if role == "admin" else ids, name)
        return self.user(email)

    def set_disabled(self, email: str, disabled: bool, by: str | None = None) -> dict:
        """Stop someone signing in for now (their sessions stop working at once), or let them again.
        Their role and customers are kept."""
        email = email.strip().lower()
        user = self.user(email)
        if user is None:
            raise UsersError(f"{email} isn't a user", 404)
        if disabled and by and by.lower() == email:
            raise UsersError("you can't disable yourself", 409)
        if disabled and user["role"] == "admin" and self._admins() == [email]:
            raise UsersError(f"{email} is the only admin; make someone else an admin first", 409)
        self.store.set_user_disabled(email, disabled)
        return self.user(email)

    def remove_user(self, email: str) -> dict:
        email = email.strip().lower()
        user = self.user(email)
        if user is None:
            raise UsersError(f"{email} isn't a user", 404)
        if user["role"] == "admin" and self._admins() == [email]:
            raise UsersError(f"{email} is the only admin; make someone else an admin first", 409)
        self.store.delete_user(email)
        return user

    def save_customer(self, name: str, customer_id: int | None = None) -> dict:
        name = (name or "").strip()
        if not name or len(name) > 80:
            raise UsersError("a customer needs a name of 1 to 80 characters")
        clash = [c for c in self.store.list_customers() if c["name"].lower() == name.lower() and c["id"] != customer_id]
        if clash:
            raise UsersError(f"there's already a customer named {clash[0]['name']}", 409)
        if customer_id is not None and not any(c["id"] == customer_id for c in self.store.list_customers()):
            raise UsersError(f"no customer with id {customer_id}", 404)
        cid = self.store.save_customer(name, customer_id)
        return next(c for c in self.customers() if c["id"] == cid)

    def remove_customer(self, customer_id: int) -> dict:
        customer = next((c for c in self.customers() if c["id"] == customer_id), None)
        if customer is None:
            raise UsersError(f"no customer with id {customer_id}", 404)
        self.store.delete_customer(customer_id)
        return customer

    def _admins(self) -> list[str]:
        """The admins who can sign in (a disabled admin doesn't count)."""
        return [u["email"] for u in self.store.list_users() if u["role"] == "admin" and not u.get("disabled")]
