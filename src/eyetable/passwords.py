"""Signing in with an email address and a password, beside Google and Microsoft.

A user (users.py) is one profile per email address: they may sign in with a password, Google or
Microsoft, whichever they like. Passwords are kept only as salted scrypt hashes.

  * When an admin adds a user (or presses Reset password), eyetable makes a temporary password
    and emails it to them; they must choose their own the first time they sign in with it. A
    temporary password works for TEMP_DAYS days.
  * "Forgot password?" emails a link with a one-time reset token (kept only as its SHA-256 hash),
    good for RESET_MINUTES minutes. The page sends the same reply whether or not the address is a
    user, so it can't be used to find out who is.
  * The emails' links point only at the page's own address (an allowed CORS origin, or the API
    itself), never one a request names elsewhere, so a reset email can't send anyone to a look-alike.

Email goes out through the SMTP server in .env (notify.py).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import html
import secrets
from typing import Any
from urllib.parse import quote, urlsplit

MIN_LENGTH = 10
TEMP_DAYS = 7
RESET_MINUTES = 60
_N, _R, _P = 2**14, 8, 1  # scrypt cost


class PasswordError(ValueError):
    def __init__(self, message: str, status: int = 400, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code  # "must_change": the page asks for a new password and sends it again


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_N, r=_R, p=_P, dklen=32)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    if not stored or not password:
        return False
    try:
        _, n, r, p, salt, digest = stored.split("$")
        got = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got.hex(), digest)


def check_rules(password: str, email: str) -> None:
    """What a chosen password must be."""
    if len(password or "") < MIN_LENGTH:
        raise PasswordError(f"a password needs at least {MIN_LENGTH} characters")
    if len(password) > 200:
        raise PasswordError("a password can have at most 200 characters")
    if password.strip().lower() in (email.lower(), email.split("@")[0].lower()):
        raise PasswordError("a password can't be your email address")


def temporary_password() -> str:
    return secrets.token_urlsafe(9)  # 12 characters


def new_reset_token() -> tuple[str, str]:
    """(the token for the link, its hash to keep)."""
    token = secrets.token_urlsafe(32)
    return token, token_hash(token)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def safe_page_url(given: str | None, allowed_origins: list[str], own_origin: str) -> str:
    """The sign-in page's address for an email's link: as the page gave it, but only if it's on an
    allowed origin (or the API's own); otherwise the API's own page."""
    default = own_origin.rstrip("/") + "/source_management/"
    if not given:
        return default
    parts = urlsplit(given)
    origin = f"{parts.scheme}://{parts.netloc}"
    if parts.scheme not in ("http", "https") or origin not in {o.rstrip("/") for o in allowed_origins} | {own_origin.rstrip("/")}:
        return default
    return f"{origin}{parts.path}"  # no query or fragment of theirs


# -- the emails -------------------------------------------------------------------------


def _mail(lines: list[str], link: str, button: str) -> tuple[str, str]:
    text = "\n\n".join(lines + [link]) + "\n"
    paras = "".join(f'<p style="margin:0 0 12px">{html.escape(x)}</p>' for x in lines)
    body = (f'<div style="font:14px/1.5 -apple-system,Segoe UI,sans-serif;color:#1d2330">{paras}'
            f'<p><a href="{html.escape(link)}" style="display:inline-block;padding:8px 16px;border-radius:6px;'
            f'background:#255f85;color:#fff;text-decoration:none">{html.escape(button)}</a></p>'
            f'<p style="color:#5d6676;font-size:12px">Or open {html.escape(link)}</p></div>')
    return text, body


def welcome_email(email: str, temp: str, page_url: str, reset: bool = False) -> tuple[str, str, str]:
    """(subject, text, html) for a temporary password."""
    subject = "Your eyetable password was reset" if reset else "You've been added to eyetable"
    lines = [
        ("An administrator reset your eyetable password." if reset else "You've been added to eyetable.")
        + f" Sign in with your email address, {email}, and this temporary password:",
        temp,
        f"You'll choose your own password when you sign in. The temporary one works for {TEMP_DAYS} days.",
        "You can also sign in with Google or Microsoft, if your account there uses this address.",
    ]
    text, body = _mail(lines, page_url, "Sign in to eyetable")
    return subject, text, body


def reset_email(page_url: str, token: str, email: str) -> tuple[str, str, str]:
    link = f"{page_url}#reset={token}&email={quote(email, safe='@')}"
    lines = [
        "Someone (we hope you) asked to reset your eyetable password.",
        f"Choose a new one with this link. It works once, for {RESET_MINUTES} minutes.",
        "If you didn't ask, ignore this email: your password stays as it is.",
    ]
    text, body = _mail(lines, link, "Choose a new password")
    return "Reset your eyetable password", text, body


def expired(set_at: dt.datetime | None, must_change: bool, now: dt.datetime | None = None) -> bool:
    """Whether a temporary password is past its days."""
    if not must_change or set_at is None:
        return False
    now = now or dt.datetime.now(dt.timezone.utc)
    if set_at.tzinfo is None:
        set_at = set_at.replace(tzinfo=dt.timezone.utc)
    return now - set_at > dt.timedelta(days=TEMP_DAYS)


def describe(row: dict[str, Any]) -> str:
    """A user's password, in a word for the admin page: none, temporary, set."""
    if not row.get("password_hash"):
        return "none"
    return "temporary" if row.get("must_change_password") else "set"
