"""Several tenants in one server.

Each tenant has an eyetable of its own: the whole API (api.create_app) over its own database, with its
own queries, jump boxes, sign-ins, schedules, load queue and encryption key. Nothing in one knows of
another, so no API call can answer with another tenant's data by mistake: it has no way to reach it.

In front of them is one door (FrontDoor), which decides whose request each is:

  * someone signed in: a tenant they've been given in the directory (control.py). If they have several (their
    customer's dev and prod, say), the one they name, or else the first; never one they haven't been given
  * a super admin, or the server's API token: the tenant they name (X-Eyetable-Tenant), or the home one
  * a tenant's own API token: that tenant
  * /t/<code>/...: a tenant's published models, which are opened by a key rather than a person

The tenant's eyetable then checks the caller again for itself, against its own people only. So a
mistake at the door ends in "you're not signed in", not in somebody else's data.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any

from starlette.concurrency import run_in_threadpool

from eyetable import billing, provision
from eyetable.control import ACTIVE, PAUSED, PENDING, TOKEN_PREFIX, Control, TenantPeople, landing
from eyetable.signin import SignIn
from eyetable.users import Directory, UsersError

log = logging.getLogger(__name__)

COUNT_EVERY_S = 300  # how often each tenant's sources are counted, for its bill

BY_KEY = re.compile(r"^/t/([0-9a-f]{12})(/api/(?:models/[^/]+/rows|mcp|odata(?:/.*)?))$")
# Before anyone is signed in there's no tenant to go to; the home eyetable answers from the whole directory
NEUTRAL = {"/api/health", "/api/signin", "/api/password/forgot", "/api/password/reset"}


class TenantLink:
    """What one tenant's eyetable knows about being one of several."""

    def __init__(self, server: "Tenants", row: dict[str, Any]):
        self.server = server
        self.id: int = row["id"]
        self.home: bool = row["home"]
        self.prefix = "" if row["home"] else f"/t/{row['code']}"
        self.people = TenantPeople(server.control, self.id)

    @property
    def front(self) -> SignIn:
        return self.server.front

    def describe(self) -> dict[str, Any]:
        t = self.server.control.tenant(self.id)
        return {k: t[k] for k in ("id", "name", "customer", "label", "home")}

    def choices(self, email: str | None, admin: bool) -> list[dict[str, Any]]:
        """The tenants someone may switch between: all of them for a super admin, or else the ones they've been given.
        None for someone with only one: what else is here isn't theirs to know."""
        control = self.server.control
        mine = control.list_tenants() if admin else control.tenants_of(email) if email else []
        return [{k: t[k] for k in ("id", "name", "customer", "label", "home", "status")} for t in mine] if admin or len(mine) > 1 else []

    @property
    def customer(self) -> dict[str, Any]:
        """Whose tenant this is: who is billed for it."""
        control = self.server.control
        return control.customer(control.tenant(self.id)["customer_id"])

    def runs_the_account(self, email: str | None, role: str) -> bool:
        """Whether a power user here may see their customer's bill and cancel: only if they're one in every tenant the
        customer has. The bill covers them all, and someone given only dev isn't told about prod, or able to end it."""
        control, customer = self.server.control, self.customer
        theirs = {t["id"] for t in control.list_tenants() if t["customer_id"] == customer["id"] and t["status"] != PENDING}
        if role != "power":
            return False
        return theirs <= {self.id} or (bool(email) and theirs <= {t for t, r in control.roles_of(email).items() if r == "power"})

    def token(self, given: str) -> dict[str, Any] | None:
        """This tenant's API token, if `given` is one (another tenant's isn't)."""
        found = self.server.control.check_token(given)
        return found if found and found["tenant_id"] == self.id else None

    # -- promotion (promote.py): the only way from one tenant to another, and only along the customer's path

    def path(self, email: str | None, role: str) -> list[dict[str, Any]]:
        """The part of its customer's promotion path someone may promote along: every stage for a super admin (or the
        server's own token), and for anyone else those they're a power user in, as long as they join up with this one."""
        control = self.server.control
        path = control.path_of(self.id)
        if role != "admin":
            power = {t for t, r in control.roles_of(email).items() if r == "power"} if email and control.may_sign_in(email) else set()
            here = next((i for i, t in enumerate(path) if t["id"] == self.id), 0)
            first = last = here
            while first > 0 and path[first - 1]["id"] in power:
                first -= 1
            while last + 1 < len(path) and path[last + 1]["id"] in power:
                last += 1
            path = path[first:last + 1] if self.id in power else []
        return path if len(path) > 1 else []

    def next(self, email: str | None, role: str) -> dict[str, Any] | None:
        path = self.path(email, role)
        ids = [t["id"] for t in path]
        at = ids.index(self.id) + 1 if self.id in ids else len(ids)
        return path[at] if at < len(path) else None

    def side(self, tenant: dict[str, Any]) -> Any:
        """A stage of the path, to promote from or to."""
        from eyetable.promote import Side

        app = self.server.app(tenant["id"]) if tenant["status"] == ACTIVE else None
        if app is None:
            raise UsersError(f"{tenant['label']}'s eyetable isn't running, so nothing can be promoted to or from it", 409)
        return Side(tenant, app)


# (the tenant's row, its link, its database logins, its encryption key) -> its eyetable; for home, the last two are None
Build = Callable[[dict[str, Any], TenantLink, "dict[str, str] | None", "str | None"], Any]


class Tenants:
    """The tenants' eyetables: made when the server starts, and as tenants are added, paused or resumed
    (by the page, or by a command run beside the server: sync notices)."""

    def __init__(self, control: Control, build: Build, front: SignIn, token: str, provision_url: str | None = None):
        self.control = control
        self.front = front  # signs people in, from the whole directory
        self.front.directory = Directory(control, control)
        self.token = token
        self._build = build
        self._provision_url = provision_url
        self._apps: dict[int, Any] = {}
        self._counted: dict[int, float] = {}
        self._lock = threading.RLock()
        self._stop = threading.Event()
        home = control.home()
        if home is None:
            raise ValueError("the tenant directory has no home tenant; run: eyetable tenants setup")
        self.home_id: int = home["id"]
        self._apps[self.home_id] = build(home, TenantLink(self, home), None, None)

    @property
    def home(self) -> Any:
        return self._apps[self.home_id]

    def apps(self) -> "list[Any]":
        with self._lock:
            return list(self._apps.values())

    def app(self, tenant_id: int) -> Any | None:
        """A tenant's eyetable; None if it isn't running (paused, not made yet, or it couldn't start)."""
        return self._apps.get(tenant_id)

    def sync(self) -> None:
        """Start the eyetables that should be running and aren't, and stop the ones that shouldn't."""
        with self._lock:
            for t in self.control.list_tenants():
                app = self._apps.get(t["id"])
                if t["home"]:
                    continue
                if t["status"] == ACTIVE and self._ended(t["customer_id"]):
                    log.info("customer %s cancelled and its notice is over: pausing tenant %s", t["customer_id"], t["id"])
                    t = self.control.pause_tenant(t["id"], True)
                if t["status"] != ACTIVE:
                    if app is not None:
                        self._halt(self._apps.pop(t["id"]))
                    continue
                if app is None:
                    try:
                        logins, key = self.control.open_tenant(t["id"])
                        app = self._build(t, TenantLink(self, t), logins, key)
                        app.state.group_runner.start()
                        app.state.fast_models.start()
                    except Exception:  # one tenant's trouble doesn't stop the others
                        log.exception("tenant %s's eyetable couldn't start", t["id"])
                        continue
                    self._apps[t["id"]] = app
                app.state.store.network.guard.allow = set(t["allow"])
                app.state.engine.server_files = t["folders"]
            for customer_id in {t["customer_id"] for t in self.control.list_tenants() if t["id"] in self._apps and not t["home"]}:
                if time.monotonic() - self._counted.get(customer_id, -1e9) >= COUNT_EVERY_S:
                    try:
                        self.count(customer_id)
                    except Exception:
                        log.exception("couldn't count customer %s's sources", customer_id)

    # -- billing (billing.py) --------------------------------------------------------

    def _ended(self, customer_id: int) -> bool:
        last_day = self.control.billing_plan(customer_id)["last_day"]
        return last_day is not None and billing.today() > last_day

    def count(self, customer_id: int) -> dict[str, str]:
        """The systems a customer has connected, in all its running tenants, noted for this month's bill. One
        that several of them connect to counts once."""
        customer = self.control.customer(customer_id)
        with self._lock:
            apps = [self._apps[t] for t in customer["tenants"] if t in self._apps]
            if not apps or customer["home"]:
                return {}
            systems: dict[str, str] = {}
            for app in apps:
                systems.update(app.state.billed_systems())
            self.control.count_sources(customer_id, len(systems))
            self._counted[customer_id] = time.monotonic()
            return systems

    def billing(self, customer_id: int) -> dict[str, Any]:
        return billing.shown(self.control.billing_plan(customer_id), self.control.billing_history(customer_id))

    def customers(self) -> list[dict[str, Any]]:
        """Each customer, with its bill (your own organization has none)."""
        return [{**c, "billing": None if c["home"] else self.billing(c["id"])} for c in self.control.list_customers()]

    def change_billing(self, customer_id: int, **values: int) -> dict[str, Any]:
        with self._lock:
            self.control.save_billing_plan(customer_id, **values)
        return next(c for c in self.customers() if c["id"] == customer_id)

    def cancel(self, customer_id: int, who: str) -> dt.date:
        """A customer cancels: the last day, for all its tenants, is after the notice it has to give. A second
        time changes nothing."""
        with self._lock:
            plan = self.control.billing_plan(customer_id)
            if plan["last_day"]:
                raise UsersError("the account is already cancelled", 409)
            last_day = billing.today() + dt.timedelta(days=plan["notice_days"])
            self.control.save_billing_plan(customer_id, cancelled_at=dt.datetime.now(dt.timezone.utc), cancelled_by=who, last_day=last_day)
            return last_day

    def keep(self, customer_id: int) -> None:
        """Take a cancellation back."""
        with self._lock:
            if not self.control.billing_plan(customer_id)["last_day"]:
                raise UsersError("the account isn't cancelled", 409)
            self.control.save_billing_plan(customer_id, cancelled_at=None, cancelled_by=None, last_day=None)

    def admins(self) -> "list[str]":
        return [u["email"] for u in self.control.list_users() if u["role"] == "admin" and not u["disabled"]]

    def start(self, interval: float = 30) -> None:
        self.sync()

        def loop() -> None:
            while not self._stop.wait(interval):
                try:
                    self.sync()
                except Exception:
                    log.exception("checking the tenants failed")

        threading.Thread(target=loop, name="eyetable-tenants", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            for tenant_id in [i for i in self._apps if i != self.home_id]:
                self._halt(self._apps.pop(tenant_id))

    @staticmethod
    def _halt(app: Any) -> None:
        app.state.group_runner.stop()
        app.state.fast_models.stop()
        app.state.load_queue.stop()
        if app.state.store.network.jumps:
            app.state.store.network.jumps.close()

    # -- the super admins' page ----------------------------------------------------

    @property
    def can_create(self) -> bool:
        return bool(self._provision_url)

    def list(self) -> list[dict[str, Any]]:
        return [{**t, "running": t["id"] in self._apps} for t in self.control.list_tenants()]

    def _one(self, tenant_id: int) -> dict[str, Any]:
        return next(t for t in self.list() if t["id"] == tenant_id)

    def add(self, name: str, customer: str | None = None) -> dict[str, Any]:
        return self.create(self.control.add_tenant(name, customer=customer)["id"])

    def create(self, tenant_id: int) -> dict[str, Any]:
        """Make a tenant's database, logins and key, and start its eyetable."""
        with self._lock:
            create(self.control, tenant_id, self._provision_url)
            self.sync()
        return self._one(tenant_id)

    def change(self, tenant_id: int, name: str | None, paused: bool | None, allow: list[str] | None, customer: str | None = None,
               folders: list[str] | None = None) -> dict[str, Any]:
        t = self.control.tenant(tenant_id)
        if customer is not None:
            t = self.control.give_to_customer(tenant_id, customer)
        if name is not None:
            self.control.rename_tenant(tenant_id, name)
        if allow is not None:
            self.control.allow_addresses(tenant_id, allow)
        if folders is not None:
            self.control.allow_folders(tenant_id, folders)
        if paused is not None:
            self.control.pause_tenant(tenant_id, paused)
            if not paused and self._ended(t["customer_id"]):  # they came back
                self.keep(t["customer_id"])
        self.sync()
        return self._one(tenant_id)

    def assign(self, email: str, roles: dict[int, str]) -> list[dict[str, Any]]:
        """Give someone exactly these tenants. What they'd been given by name in one that's taken away goes too."""
        for tenant_id in self.control.assign(email, roles):
            app = self.app(tenant_id)
            if app is not None:
                app.state.store.forget_person(email)
        return self.control.tenants_of(email)


def create(control: Control, tenant_id: int, provision_url: str | None) -> dict[str, Any]:
    """Make a tenant's database, logins and encryption key."""
    from cryptography.fernet import Fernet

    t = control.tenant(tenant_id)
    if t["status"] != PENDING:
        raise UsersError(f"{t['label']} already has its eyetable", 409)
    if not control.secret_key:
        raise UsersError("set EYETABLE_SECRET_KEY first: the tenant's logins and key are kept encrypted with it", 409)
    if not provision_url:
        raise UsersError(f"{t['label']} is on the list, but its database couldn't be made: EYETABLE_PROVISION_DATABASE_URL isn't "
                         "set on the server (see the README)", 409)
    try:
        logins = provision.create_tenant(provision_url, tenant_id)
    except provision.ProvisionError as exc:
        raise UsersError(str(exc), 502) from None
    return control.set_logins(tenant_id, logins, Fernet.generate_key().decode())


class FrontDoor:
    """The server's one ASGI app: finds whose request it is, and hands it to that tenant's eyetable."""

    def __init__(self, tenants: Tenants):
        self.tenants = tenants
        self.state = tenants.home.state  # what `serve` sets up on an app: the scheduler, mail

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.tenants.home(scope, receive, send)
            return
        app, path, refused = await run_in_threadpool(self.whose, scope)
        inner = {**scope, "path": path, "raw_path": path.encode(), "root_path": "", "state": {**scope.get("state", {}), "refused": refused}}
        await app(inner, receive, send)

    def whose(self, scope: dict[str, Any]) -> tuple[Any, str, tuple[int, str] | None]:
        """(the eyetable, the path to ask it for, and (status, why) if it's to be refused instead)."""
        home, path = self.tenants.home, scope["path"]
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        control = self.tenants.control
        by_key = BY_KEY.match(path)
        if path.startswith("/t/"):
            t = next((t for t in control.list_tenants() if t["code"] == by_key.group(1)), None) if by_key else None
            app = self.tenants.app(t["id"]) if t and t["status"] == ACTIVE else None
            return (app, by_key.group(2), None) if app else (home, "/api/models", (404, "there's nothing at this address"))
        if not (path.startswith("/api/") or path == "/hook") or path in NEUTRAL or scope["method"] == "OPTIONS" \
                or (path == "/api/session" and scope["method"] == "POST"):
            return home, path, None

        scheme, _, bearer = headers.get("authorization", "").partition(" ")
        given = bearer.strip() if scheme.lower() == "bearer" else ""
        if path in ("/hook", "/api/hook"):  # the webhook takes its key other ways too (api.hook_caller_allowed)
            from urllib.parse import parse_qs

            query = parse_qs(scope.get("query_string", b"").decode("latin-1"))
            given = (query.get("key") or [""])[-1] or headers.get("x-hook-key", "") or given
        asked = headers.get("x-eyetable-tenant", "").strip()
        if given.startswith(TOKEN_PREFIX):
            found = control.check_token(given)
            return self._to(found["tenant_id"], path) if found else (home, path, None)  # home says 401
        if given and secrets.compare_digest(given.encode(), self.tenants.token.encode()):
            return self._asked(asked, path)
        person = self.tenants.front.check_session(given) if given else None
        account = control.may_sign_in(person.email) if person else None
        if person is None or account is None:  # not signed in, or only on the home eyetable's list in .env
            return home, path, None
        if account == "admin":
            return self._asked(asked, path)
        mine = control.tenants_of(person.email)
        if asked:  # the same answer whether there's no such tenant or it's just not theirs
            if asked not in {str(t["id"]) for t in mine}:
                return home, path, (403, "that isn't a tenant you've been given; ask your eyetable administrator")
            return self._to(int(asked), path)
        first = landing(mine)
        return self._to(first["id"] if first else None, path)

    def _asked(self, asked: str, path: str) -> tuple[Any, str, tuple[int, str] | None]:
        if not asked:
            return self.tenants.home, path, None
        if not asked.isdigit() or not any(t["id"] == int(asked) for t in self.tenants.control.list_tenants()):
            return self.tenants.home, path, (404, "there's no such tenant")
        return self._to(int(asked), path)

    def _to(self, tenant_id: int | None, path: str) -> tuple[Any, str, tuple[int, str] | None]:
        home = self.tenants.home
        t = next((t for t in self.tenants.control.list_tenants() if t["id"] == tenant_id), None)
        if t is None:
            return home, path, (403, "you haven't been given a tenant here yet; ask your eyetable administrator")
        if t["status"] == PENDING:
            return home, path, (503, f"{t['label']}'s eyetable isn't set up yet")
        if t["status"] == PAUSED:
            return home, path, (403, f"{t['label']}'s eyetable is paused; ask your eyetable administrator")
        app = self.tenants.app(t["id"])
        return (app, path, None) if app else (home, path, (503, f"{t['label']}'s eyetable isn't running; ask your eyetable administrator"))
