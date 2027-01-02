"""Signing in to the page with a Google or Microsoft (Entra ID) account instead of the API token.

The page signs the person in with Google or Microsoft and sends what it got to
POST /api/session:

  * Google: the short-lived access token from "Sign in with Google". The server
    asks Google's tokeninfo endpoint about it, and accepts it only if it was
    issued to eyetable's own OAuth client and carries a verified email.
  * Microsoft: the ID token from "Sign in with Microsoft". The server checks its
    signature against the tenant's published keys, that it was issued to
    eyetable's app registration (EYETABLE_MS_CLIENT_ID) in the expected tenant
    (EYETABLE_MS_TENANT_ID), and that it hasn't expired; the person is their
    sign-in name, an email address (preferred_username).

The email must be on the allow list, EYETABLE_ALLOWED_USERS: comma-separated
addresses, and "@example.com" for everyone at a domain. With no list, nobody
can sign in this way and the API token is the only way in.

The answer is a session: a token the page then uses in place of the API token,
good for EYETABLE_SESSION_HOURS (12 by default). It names the person and is
signed with a key made from the API token, so it survives restarts and
changing the API token ends every session.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

from eyetable.ratelimit import SlidingWindow

PREFIX = "ets1."
GOOGLE_TOKENINFO = "https://oauth2.googleapis.com/tokeninfo"
# The OAuth client of the page's "Sign in with Google" (public, like the page's own copy).
DEFAULT_GOOGLE_CLIENT_ID = "946481321542-o8rgrirru07iie5hlg892chjoj5329p7.apps.googleusercontent.com"
PERSONAL_TENANT = "9188040d-6c67-4c5b-b112-36a304b66dad"  # the tenant ID of personal Microsoft accounts
MICROSOFT_LOGIN = "https://login.microsoftonline.com"


WRONG_PASSWORDS = 10  # for one email address in 15 minutes


class SignInError(ValueError):
    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


class TooManyPasswords(SignInError):
    """An address has had too many wrong passwords; `wait` seconds until it may have another try."""

    def __init__(self, message: str, wait: float):
        super().__init__(message, 429)
        self.wait = wait


@dataclass
class Person:
    email: str
    provider: str  # "google" | "microsoft"
    name: str | None = None


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def parse_allowed(text: str | None) -> list[str]:
    return [x.strip().lower() for x in (text or "").replace(";", ",").split(",") if x.strip()]


# checked against when the address isn't a user, so a wrong address takes as long as a wrong password
_DUMMY_HASH = "scrypt$16384$8$1$" + "00" * 16 + "$" + "00" * 32


class SignIn:
    def __init__(self, api_token: str, allowed: list[str] | str | None = None,
                 google_client_id: str | None = DEFAULT_GOOGLE_CLIENT_ID,
                 ms_client_id: str | None = None, ms_tenant_id: str | None = None,
                 session_hours: float = 12, client: httpx.Client | None = None):
        self.allowed = parse_allowed(allowed) if isinstance(allowed, str) or allowed is None else [a.lower() for a in allowed]
        self.google_client_id = google_client_id or None
        self.ms_client_id = ms_client_id or None
        self.ms_tenant_id = ms_tenant_id or None
        self.session_seconds = int(session_hours * 3600)
        self._key = hashlib.sha256(b"eyetable-session:" + api_token.encode()).digest()
        self._client = client
        self._jwks: Any = None
        self._lock = threading.Lock()
        self.directory: Any = None  # users.Directory: the users table (set by create_app)
        # Wrong passwords for each email address, wherever they come from (ratelimit.py counts callers)
        self.password_failures = SlidingWindow(WRONG_PASSWORDS, 900)

    # -- what the page may offer -------------------------------------------------

    def options(self) -> dict[str, Any]:
        """What the page needs to offer sign-in (none of it secret)."""
        return {
            "enabled": bool(self.allowed) or bool(self.directory and self.directory.any_users()),
            "google": {"client_id": self.google_client_id} if self.google_client_id else None,
            "microsoft": {"client_id": self.ms_client_id, "tenant_id": self.ms_tenant_id}
            if self.ms_client_id and self.ms_tenant_id else None,
            "password": bool(self.directory),  # an email address and password (passwords.py)
            "session_hours": self.session_seconds / 3600,
        }

    def role_of(self, email: str) -> str | None:
        """The person's role (users.py), or None if they may not sign in. The users table decides;
        an address on the older EYETABLE_ALLOWED_USERS list that isn't in it counts as an operator."""
        email = email.strip().lower()
        role = self.directory.role_of(email) if self.directory else None
        if role:
            return role
        if self.directory and self.directory.people.knows(email):
            return None  # disabled, or (with tenants) someone else's: the list doesn't let them back in
        domain = "@" + email.rsplit("@", 1)[-1] if "@" in email else None
        return "operator" if any(a == email or (a.startswith("@") and a == domain) for a in self.allowed) else None

    def is_allowed(self, email: str) -> bool:
        return self.role_of(email) is not None

    # -- checking what the page sent ------------------------------------------------

    def _http(self) -> httpx.Client:
        return self._client or httpx.Client(timeout=15)

    def verify_google(self, access_token: str) -> Person:
        if not self.google_client_id:
            raise SignInError("Google sign-in isn't set up on this server", 400)
        try:
            r = self._http().get(GOOGLE_TOKENINFO, params={"access_token": access_token})
        except httpx.HTTPError as exc:
            raise SignInError(f"couldn't reach Google to check the sign-in ({type(exc).__name__})", 502) from None
        if r.status_code != 200:
            raise SignInError("Google didn't accept that sign-in; sign in again")
        info = r.json()
        if self.google_client_id not in (info.get("aud"), info.get("azp")):
            raise SignInError("that Google sign-in was made for a different app")
        if str(info.get("email_verified")).lower() != "true" or not info.get("email"):
            raise SignInError("that Google account has no verified email address")
        return Person(info["email"].lower(), "google")

    def _signing_key(self, token: str):
        import jwt

        with self._lock:
            if self._jwks is None:
                self._jwks = jwt.PyJWKClient(f"{MICROSOFT_LOGIN}/{self.ms_tenant_id}/discovery/v2.0/keys",
                                             cache_keys=True, lifespan=3600)
            return self._jwks.get_signing_key_from_jwt(token).key

    def verify_microsoft(self, id_token: str, key: Any = None) -> Person:
        import jwt

        if not (self.ms_client_id and self.ms_tenant_id):
            raise SignInError("Microsoft sign-in isn't set up on this server (EYETABLE_MS_CLIENT_ID and "
                              "EYETABLE_MS_TENANT_ID)", 400)
        try:
            key = key if key is not None else self._signing_key(id_token)
            claims = jwt.decode(id_token, key, algorithms=["RS256"], audience=self.ms_client_id,
                                options={"require": ["exp", "iss", "aud", "tid"]}, leeway=60)
        except jwt.PyJWKClientError as exc:
            raise SignInError(f"couldn't get Microsoft's signing keys ({exc})", 502) from None
        except jwt.ExpiredSignatureError:
            raise SignInError("that Microsoft sign-in has expired; sign in again") from None
        except jwt.InvalidTokenError as exc:
            raise SignInError(f"Microsoft sign-in not accepted ({exc})") from None
        # Which accounts count: one organization (EYETABLE_MS_TENANT_ID is its tenant ID), or, with
        # "common", any Microsoft account: any organization's, or a personal one (outlook.com, ...);
        # "organizations" any organization's; "consumers" personal ones only. The users table then
        # decides who gets in, so no one has to be a guest in eyetable's own tenant.
        tenant, tid = self.ms_tenant_id.lower(), claims["tid"].lower()
        personal = tid == PERSONAL_TENANT
        if tenant == "organizations" and personal:
            raise SignInError("personal Microsoft accounts can't sign in here; use a work or school account")
        if tenant == "consumers" and not personal:
            raise SignInError("only personal Microsoft accounts can sign in here")
        if tenant not in ("organizations", "common", "consumers") and tid != tenant:
            raise SignInError("that Microsoft account is from a different organization")
        if claims["iss"] != f"{MICROSOFT_LOGIN}/{claims['tid']}/v2.0":
            raise SignInError("that Microsoft sign-in wasn't issued by Entra ID")
        # The sign-in name: an organization's can only use a domain it has proven it owns, and a personal
        # account's is the address Microsoft verified. The optional email claim is neither, so with other
        # organizations allowed it isn't trusted.
        single = tenant not in ("organizations", "common", "consumers")
        email = claims.get("preferred_username") or (claims.get("email") or claims.get("upn") if single else None)
        if not email or "@" not in email:
            raise SignInError("that Microsoft account has no email-style sign-in name")
        return Person(email.lower(), "microsoft", claims.get("name"))

    def sign_in(self, provider: str, token: str) -> dict[str, Any]:
        """Check a sign-in and, for someone on the allow list, start a session."""
        if not self.options()["enabled"]:
            raise SignInError("signing in with an account isn't switched on yet: no users have been added; "
                              "an admin adds them on the admin page (sign in there with the API token)", 403)
        if provider == "google":
            person = self.verify_google(token)
        elif provider == "microsoft":
            person = self.verify_microsoft(token)
        else:
            raise SignInError("provider is google or microsoft", 400)
        role = self.role_of(person.email)
        if role is None:
            raise SignInError(f"{person.email} isn't a user of eyetable; ask an admin to add you", 403)
        if self.directory:
            self.directory.people.touch_sign_in(person.email, person.provider, person.name)
        return {**self.session_for(person), "role": role}

    def lift_password_pause(self, email: str) -> None:
        """Forget an address's wrong passwords: the right one was given, or it has a new one."""
        self.password_failures.clear(email.strip().lower())

    def sign_in_password(self, email: str, password: str, new_password: str | None = None) -> dict[str, Any]:
        """Sign in with an email address and password (passwords.py). A temporary password needs
        `new_password` too: the first answer without one is a 409 asking for it."""
        from eyetable import passwords as pw

        if not self.directory:
            raise SignInError("signing in with a password isn't available on this server", 400)
        email = (email or "").strip().lower()
        # Counted before it's checked, so guesses sent all at once can't slip past, and for any address,
        # so the answer doesn't tell who is a user.
        wait = self.password_failures.hit(email)
        if wait:
            minutes = int(wait // 60) + 1
            raise TooManyPasswords(f"too many wrong passwords for this email address; try again in {minutes} "
                                   f"minute{'' if minutes == 1 else 's'}, or use Forgot password", wait)
        row = self.directory.people.get_password(email) if email else None
        role = self.role_of(email) if row else None
        stored = row["password_hash"] if row else None
        ok = pw.check_password(password or "", stored or _DUMMY_HASH)  # the same work whether or not they're a user
        if not (row and stored and role and ok):
            raise SignInError("wrong email address or password", 401)
        self.lift_password_pause(email)
        if row["must_change_password"]:
            if pw.expired(row["password_set_at"], True):
                raise SignInError("that temporary password has expired; use Forgot password, or ask an admin to reset it", 401)
            if not new_password:
                raise SignInError("choose your own password to finish signing in", 409)
            if new_password == password:
                raise SignInError("choose a new password, not the temporary one", 400)
            try:
                pw.check_rules(new_password, email)
            except pw.PasswordError as exc:
                raise SignInError(str(exc), 400) from None
            self.directory.people.set_password(email, pw.hash_password(new_password), False)
        person = Person(email, "password", row.get("name"))
        self.directory.people.touch_sign_in(email, "password", None)
        return {**self.session_for(person), "role": role}

    # -- sessions -----------------------------------------------------------------

    def session_for(self, person: Person, now: float | None = None) -> dict[str, Any]:
        expires = int((now or time.time()) + self.session_seconds)
        payload = _b64(json.dumps({"e": person.email, "p": person.provider, "n": person.name, "x": expires},
                                  separators=(",", ":")).encode())
        signature = _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())
        return {"session": f"{PREFIX}{payload}.{signature}", "email": person.email, "provider": person.provider,
                "name": person.name, "expires": expires}

    def check_session(self, token: str, now: float | None = None) -> Person | None:
        """The person a session token stands for, or None (not a session, tampered with, expired,
        or no longer on the allow list)."""
        if not token.startswith(PREFIX):
            return None
        try:
            payload, signature = token[len(PREFIX):].split(".")
            expected = _b64(hmac.new(self._key, payload.encode(), hashlib.sha256).digest())
            if not hmac.compare_digest(signature, expected):
                return None
            data = json.loads(_unb64(payload))
        except (ValueError, TypeError):
            return None
        if data.get("x", 0) < (now or time.time()) or not self.is_allowed(data.get("e", "")):
            return None
        return Person(data["e"], data.get("p", "?"), data.get("n"))
