"""Who may use eyetable, with what role, and for which customers.

People sign in to the source management page with a Google or Microsoft account (signin.py);
only addresses in eyetable.users get in. Each has one role:

  * admin     Super admin: everything, including the admin page (users and customers)
  * power     Power user: everything else, including what affects everyone: saved passwords and
              keys, connecting new databases, destinations, jump boxes, deleting tables
  * operator  Developer: load data, set keys and schedules, write models and views. They use
              the connections power users made, but never see, add or change a password or key
  * reader    Read-only: look and query, and change nothing

(The short names are what's stored; ROLE_NAMES are what people see.)

Customers are kept in eyetable.customers; eyetable.user_customers says which customers each
user belongs to. An admin belongs to every customer, without being listed. The API token is
an admin too (for scripts, and to get in when no one can sign in).

The first admin is added with `eyetable users add you@example.com --role admin`, or on the
admin page while connected with the API token.
"""

from __future__ import annotations

import re
from typing import Any

from eyetable import access as access_mod
from eyetable.store import CoreStore

ROLES = ("admin", "power", "operator", "reader")
ROLE_NAMES = {"admin": "Super admin", "power": "Power user", "operator": "Developer", "reader": "Read-only"}
ROLE_WHAT = {
    "admin": "Everything, including this page",
    "power": "Everything but this page: also saved passwords and keys, destinations, and deleting tables",
    "operator": "Load data, set keys and schedules, write models and views. Can’t see or change saved passwords, "
                "set destinations or delete tables",
    "reader": "Look and query only",
}
EMAIL = re.compile(r"^[^@\s,;<>\"]+@[^@\s,;<>\"]+\.[^@\s,;<>\".]{2,}$")

# What a reader may still send (all reads; nothing here changes anything)
READER_POSTS = {"/api/query", "/api/objects/kind", "/api/schedule/preview", "/api/session", "/api/mcp", "/api/data-keys"}


class UsersError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def clean_email(email: str) -> str:
    email = (email or "").strip().lower()
    if not EMAIL.match(email) or len(email) > 254:
        raise UsersError(f"{email or 'that'} isn't an email address")
    return email


# a model query reads only (POST /api/models/<name>/query), and a data key is its owner's own
READER_POST_PATTERNS = (re.compile(r"^/api/models/[^/]+/query$"), re.compile(r"^/api/data-keys/\d+$"))


# What only a power user (or super admin) may change, and what to say to a developer who tries
_CONNECT = "connecting a system that needs a password, key or sign-in"
POWER_ONLY = tuple((re.compile(p), methods, what) for p, methods, what in (
    (r"^/api/destinations(/|$)", None, "changing destinations"),
    (r"^/api/sources/[^/]+/destination$", None, "choosing where a source's data goes"),
    (r"^/api/saved-secrets(/|$)", None, "changing saved secrets"),
    (r"^/api/jumps(/|$)", None, "changing jump boxes"),
    (r"^/api/promotion(/|$)", None, "promoting to another tenant"),
    (r"^/api/sources/[^/]+/jump$", None, "changing how a source is reached"),
    (r"^/api/db/(inspect|load)$", None, _CONNECT),
    (r"^/api/entra/sign-in$", None, _CONNECT),
    (r"^/api/google(/|$)", None, "changing the saved Google sign-in"),
    (r"^/api/models/[^/]+/api$", None, "publishing a model, which makes a key that opens it"),
    (r"^/api/models/[^/]+/limits(/|$)", None, "choosing which rows of a model people see"),
    (r"^/api/tables/[^/]+/key$", ("DELETE",), "clearing a natural key, which ends the table's history,"),
))


def needs_power(what: str) -> str:
    return f"{what} is for power users; ask one, or an admin"


def is_power(role: str | None) -> bool:
    return role in ("admin", "power")


def parse_role(text: str | None) -> str:
    """A role as stored, from its short name or the name people see ("Power user" -> power)."""
    words = re.sub(r"[\s_-]+", " ", (text or "").strip().lower())
    names = {re.sub(r"[\s_-]+", " ", n.lower()): r for r, n in ROLE_NAMES.items()}
    role = names.get(words, words)
    if role not in ROLES:
        raise UsersError(f"the role is one of {', '.join(ROLE_NAMES.values())}")
    return role


def allowed_for(role: str | None, method: str, path: str) -> str | None:
    """Why a request isn't allowed for a role, or None if it is."""
    if path.startswith("/api/admin"):
        return None if role == "admin" else "only super admins can manage users and customers"
    if role == "reader" and method not in ("GET", "HEAD", "OPTIONS") and path not in READER_POSTS \
            and not any(p.match(path) for p in READER_POST_PATTERNS):
        return "a read-only user can look and query but not change anything; ask an admin for the developer role"
    if not is_power(role) and method not in ("GET", "HEAD", "OPTIONS"):
        for pattern, methods, what in POWER_ONLY:
            if pattern.match(path) and (methods is None or method in methods):
                return needs_power(what)
    return None


class Directory:
    """The users, their roles and customers (eyetable.users, customers, user_customers)."""

    def __init__(self, store: CoreStore, people: Any = None):
        """`people` is where the users are kept, when that isn't eyetable's own database: a tenant's
        part of the server's directory (control.TenantPeople)."""
        self.store = store
        self.people = people or store

    # -- reading -------------------------------------------------------------------

    def role_of(self, email: str) -> str | None:
        return self.people.get_user_role(email.strip().lower())

    def access_of(self, email: str, role: str | None) -> access_mod.Access:
        """Which data they see. Power users and super admins see everything."""
        if role in access_mod.SEES_ALL_ROLES:
            return access_mod.EVERYTHING
        email = email.strip().lower()
        if self.people.get_user_role(email) is None:  # on the older EYETABLE_ALLOWED_USERS list, not in the table
            return access_mod.EVERYTHING
        return access_mod.load(self.people.get_user_access(email))

    def any_users(self) -> bool:
        return self.people.count_users() > 0

    def customers(self) -> list[dict[str, Any]]:
        members = self.people.customer_members()
        admins = [u["email"] for u in self.people.list_users() if u["role"] == "admin"]
        return [{**c, "members": sorted(set(members.get(c["id"], [])) | set(admins))} for c in self.people.list_customers()]

    def users(self) -> list[dict[str, Any]]:
        everyone = self.people.list_customers()
        out = []
        for u in self.people.list_users():
            listed = self.people.user_customer_ids(u["email"])
            all_ = u["role"] == "admin"
            from eyetable.passwords import describe

            public = {k: v for k, v in u.items() if k not in ("password_hash", "must_change_password")}  # never the hash
            public["access"] = access_mod.load(u["access"]).as_dict()
            sees = access_mod.EVERYTHING if u["role"] in access_mod.SEES_ALL_ROLES else access_mod.load(u["access"])
            out.append({**public, "sees": sees.describe(), "sees_nothing": sees.nothing, "password": describe(u), "disabled": bool(u.get("disabled")), "all_customers": all_,
                        "customers": [c["id"] for c in everyone] if all_ else listed})
        return out

    def user(self, email: str) -> dict[str, Any] | None:
        email = email.strip().lower()
        return next((u for u in self.users() if u["email"] == email), None)

    # -- changing ------------------------------------------------------------------

    def save_user(self, email: str, role: str, customer_ids: list[int] | None = None, name: str | None = None,
                  access: dict[str, Any] | None = None) -> dict:
        """`access` is {"all", "tags", "except"} (access.py); None leaves it as it was, nothing for a new user."""
        email = clean_email(email)
        role = parse_role(role)
        if role != "admin" and self.role_of(email) == "admin" and self._admins() == [email]:
            raise UsersError(f"{email} is the only super admin; make someone else one first", 409)
        known = {c["id"] for c in self.people.list_customers()}
        ids = sorted(set(customer_ids or []))
        unknown = [i for i in ids if i not in known]
        if unknown:
            raise UsersError(f"no customer with id {', '.join(map(str, unknown))}", 404)
        if access is not None:
            # a tag they already have stays, even if no source has it now
            before = access_mod.load(self.people.get_user_access(email))
            tags = {t for t, _ in self.store.all_tags()} | before.tags | before.minus
            try:
                access = access_mod.clean(access, tags).as_dict()
            except access_mod.AccessError as exc:
                raise UsersError(str(exc)) from None
        self.people.save_user(email, role, None if role == "admin" else ids, name, access)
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
            raise UsersError(f"{email} is the only super admin; make someone else one first", 409)
        self.people.set_user_disabled(email, disabled)
        return self.user(email)

    def remove_user(self, email: str) -> dict:
        email = email.strip().lower()
        user = self.user(email)
        if user is None:
            raise UsersError(f"{email} isn't a user", 404)
        if user["role"] == "admin" and self._admins() == [email]:
            raise UsersError(f"{email} is the only super admin; make someone else one first", 409)
        self.people.delete_user(email)
        return user

    def save_customer(self, name: str, customer_id: int | None = None) -> dict:
        name = (name or "").strip()
        if not name or len(name) > 80:
            raise UsersError("a customer needs a name of 1 to 80 characters")
        clash = [c for c in self.people.list_customers() if c["name"].lower() == name.lower() and c["id"] != customer_id]
        if clash:
            raise UsersError(f"there's already a customer named {clash[0]['name']}", 409)
        if customer_id is not None and not any(c["id"] == customer_id for c in self.people.list_customers()):
            raise UsersError(f"no customer with id {customer_id}", 404)
        cid = self.people.save_customer(name, customer_id)
        return next(c for c in self.customers() if c["id"] == cid)

    def remove_customer(self, customer_id: int) -> dict:
        customer = next((c for c in self.customers() if c["id"] == customer_id), None)
        if customer is None:
            raise UsersError(f"no customer with id {customer_id}", 404)
        self.people.delete_customer(customer_id)
        return customer

    def _admins(self) -> list[str]:
        """The admins who can sign in (a disabled admin doesn't count)."""
        return [u["email"] for u in self.people.list_users() if u["role"] == "admin" and not u.get("disabled")]
