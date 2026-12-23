"""Several tenants in one server.

Each tenant has an eyetable of its own: the whole API (api.create_app) over its own database, with its
own queries, jump boxes, sign-ins, schedules, load queue and encryption key. Nothing in one knows of
another, so no API call can answer with another tenant's data by mistake: it has no way to reach it.

In front of them is one door (FrontDoor), which decides whose request each is:

  * someone signed in: the tenant they belong to in the directory (control.py), whatever they ask for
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
from eyetable.control import ACTIVE, PAUSED, PENDING, TOKEN_PREFIX, Control, TenantPeople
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
        return {k: t[k] for k in ("id", "name", "home")}

    def all(self) -> list[dict[str, Any]]:
        return [{k: t[k] for k in ("id", "name", "home", "status")} for t in self.server.control.list_tenants()]

    def token(self, given: str) -> dict[str, Any] | None:
        """This tenant's API token, if `given` is one (another tenant's isn't)."""
        found = self.server.control.check_token(given)
        return found if found and found["tenant_id"] == self.id else None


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
                if t["status"] == ACTIVE and self._ended(t["id"]):
                    log.info("tenant %s cancelled and its notice is over: pausing it", t["id"])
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
                if time.monotonic() - self._counted.get(t["id"], -1e9) >= COUNT_EVERY_S:
                    try:
                        self.count(t["id"])
                    except Exception:
                        log.exception("couldn't count tenant %s's sources", t["id"])

    # -- billing (billing.py) --------------------------------------------------------

    def _ended(self, tenant_id: int) -> bool:
        last_day = self.control.billing_plan(tenant_id)["last_day"]
        return last_day is not None and billing.today() > last_day

    def count(self, tenant_id: int) -> dict[str, str]:
        """The systems a running tenant has connected, noted for this month's bill."""
        with self._lock:
            app = self._apps.get(tenant_id)
            if app is None:
                return {}
            systems = app.state.billed_systems()
            self.control.count_sources(tenant_id, len(systems))
            self._counted[tenant_id] = time.monotonic()
            return systems

    def billing(self, tenant_id: int) -> dict[str, Any] | None:
        if tenant_id == self.home_id:
            return None
        return billing.shown(self.control.billing_plan(tenant_id), self.control.billing_history(tenant_id))

    def change_billing(self, tenant_id: int, **values: int) -> dict[str, Any]:
        with self._lock:
            self.control.save_billing_plan(tenant_id, **values)
        return self._one(tenant_id)

    def cancel(self, tenant_id: int, who: str) -> dt.date:
        """A tenant cancels: its last day is after the notice it has to give. A second time changes nothing."""
        with self._lock:
            plan = self.control.billing_plan(tenant_id)
            if plan["last_day"]:
                raise UsersError("the account is already cancelled", 409)
            last_day = billing.today() + dt.timedelta(days=plan["notice_days"])
            self.control.save_billing_plan(tenant_id, cancelled_at=dt.datetime.now(dt.timezone.utc), cancelled_by=who, last_day=last_day)
            return last_day

    def keep(self, tenant_id: int) -> None:
        """Take a cancellation back."""
        with self._lock:
            if not self.control.billing_plan(tenant_id)["last_day"]:
                raise UsersError("the account isn't cancelled", 409)
            self.control.save_billing_plan(tenant_id, cancelled_at=None, cancelled_by=None, last_day=None)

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
        return [{**t, "running": t["id"] in self._apps, "billing": self.billing(t["id"])} for t in self.control.list_tenants()]

    def _one(self, tenant_id: int) -> dict[str, Any]:
        return next(t for t in self.list() if t["id"] == tenant_id)

    def add(self, name: str) -> dict[str, Any]:
        return self.create(self.control.add_tenant(name)["id"])

    def create(self, tenant_id: int) -> dict[str, Any]:
        """Make a tenant's database, logins and key, and start its eyetable."""
        with self._lock:
            create(self.control, tenant_id, self._provision_url)
            self.sync()
        return self._one(tenant_id)

    def change(self, tenant_id: int, name: str | None, paused: bool | None, allow: list[str] | None) -> dict[str, Any]:
        self.control.tenant(tenant_id)
        if name is not None:
            self.control.rename_tenant(tenant_id, name)
        if allow is not None:
            self.control.allow_addresses(tenant_id, allow)
        if paused is not None:
            self.control.pause_tenant(tenant_id, paused)
            if not paused and tenant_id != self.home_id and self._ended(tenant_id):  # they came back
                self.keep(tenant_id)
        self.sync()
        return self._one(tenant_id)


def create(control: Control, tenant_id: int, provision_url: str | None) -> dict[str, Any]:
    """Make a tenant's database, logins and encryption key."""
    from cryptography.fernet import Fernet

    t = control.tenant(tenant_id)
    if t["status"] != PENDING:
        raise UsersError(f"{t['name']} already has its eyetable", 409)
    if not control.secret_key:
        raise UsersError("set EYETABLE_SECRET_KEY first: the tenant's logins and key are kept encrypted with it", 409)
    if not provision_url:
        raise UsersError(f"{t['name']} is on the list, but its database couldn't be made: EYETABLE_PROVISION_DATABASE_URL isn't "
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
        place = control.place_of(person.email) if person else None
        if person is None or place is None:  # not signed in, or only on the home eyetable's list in .env
            return home, path, None
        if place[0] == "admin":
            return self._asked(asked, path)
        if asked and asked != str(place[1]):
            return home, path, (403, "you belong to another organization's eyetable")
        return self._to(place[1], path)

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
            return home, path, (403, "you don't belong to an organization here yet; ask your eyetable administrator")
        if t["status"] == PENDING:
            return home, path, (503, f"{t['name']}'s eyetable isn't set up yet")
        if t["status"] == PAUSED:
            return home, path, (403, f"{t['name']}'s eyetable is paused; ask your eyetable administrator")
        app = self.tenants.app(t["id"])
        return (app, path, None) if app else (home, path, (503, f"{t['name']}'s eyetable isn't running; ask your eyetable administrator"))
