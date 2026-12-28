"""Saved secrets: a password, key or token kept once under a name, and used by any source or destination.

A source's config holds eyetable-saved:<name> where its own encrypted secret would be. Only the places in
PLACES may hold one: everything typed into a source is encrypted before it's stored, so typing
eyetable-saved:erp as a password or into a request is just that text, and never another system's secret.

The values are encrypted like every other secret (credentials.py), and nothing here ever gives one back.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterator
from typing import Any

from eyetable.credentials import ENC_PREFIX, SecretKeyError, decrypt_secrets, encrypt_secret

PREFIX = "eyetable-saved:"
NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_REF = re.compile(r"^eyetable-saved:([a-z][a-z0-9_]{0,63})(?:\|(.*))?$", re.S)
EXPIRES_SOON_DAYS = 30


class SavedSecretError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def ref(name: str, scheme: str | None = None) -> str:
    """`scheme`: the "Bearer " that goes in front of the value in this place."""
    return f"{PREFIX}{name}" + (f"|{scheme}" if scheme else "")


def read(value: Any) -> tuple[str, str] | None:
    """(name, scheme) if a place holds a saved secret."""
    found = _REF.match(value) if isinstance(value, str) else None
    return (found.group(1), found.group(2) or "") if found else None


def places(config: dict[str, Any]) -> Iterator[tuple[str, Any]]:
    """(place, what it holds) for each place of a config that may hold a saved secret."""
    if config.get("password"):
        yield "password", config["password"]
    variables = config.get("variables")
    if isinstance(variables, dict):
        for name, value in variables.items():
            if re.fullmatch(r"secret_\d+", name):
                yield name, value


def put(config: dict[str, Any], place: str, value: Any) -> dict[str, Any]:
    if place == "password":
        return {**config, "password": value}
    return {**config, "variables": {**config["variables"], place: value}}


def used_in(config: dict[str, Any]) -> dict[str, str]:
    """{place: name} of the saved secrets a config uses."""
    return {p: found[0] for p, v in places(config) if (found := read(v))}


def open_config(store: Any, config: dict[str, Any], key: str | None) -> dict[str, Any]:
    """A config with every secret in it readable: its own, and the saved ones it uses."""
    uses = [(p, *found) for p, v in places(config) if (found := read(v))]  # before anything is decrypted
    out = decrypt_secrets(config, key)
    for place, name, scheme in uses:
        held = store.saved_value(name)
        if held is None:
            raise SecretKeyError(f"it uses the saved secret {name}, which no longer exists")
        out = put(out, place, scheme + decrypt_secrets(held, key))
    return out


class SavedSecrets:
    """What the page's Saved secrets does. Values go in and are never shown."""

    def __init__(self, store: Any, key: Any):
        self.store = store
        self._key = key  # () -> the key ring

    @staticmethod
    def _users(store: Any) -> list[tuple[str, str, dict[str, Any]]]:
        return [("source", s.name, s.config) for s in store.list_sources()] + [("destination", d.id, d.config) for d in store.list_destinations()]

    @staticmethod
    def _what(place: str, config: dict[str, Any]) -> str:
        from eyetable.curl import secret_places

        if place == "password":
            return "client secret" if "dynamics" in config else "password"
        try:
            return next(p["where"] for p in secret_places(config) if p["name"] == place)
        except (KeyError, IndexError, StopIteration):
            return "the request"

    def _bare(self, value: str) -> tuple[str, str]:
        """(scheme, value) of something encrypted: "Bearer " and the token."""
        from eyetable.curl import auth_scheme

        plain = decrypt_secrets(value, self._key())
        scheme = auth_scheme(plain) or ""
        return scheme, plain[len(scheme):]

    def list(self) -> dict[str, Any]:
        """The saved secrets, what uses each, and the secrets kept inside sources, those alike together."""
        used, own, alike = {}, [], {}
        last = self.store.saved_uses()
        for kind, name, config in self._users(self.store):
            for place, value in places(config):
                here = {"kind": kind, "name": name, "place": place, "what": self._what(place, config)}
                if found := read(value):
                    used.setdefault(found[0], []).append({**here, "last_used": last.get((found[0], f"{kind}:{name}"))})
                elif isinstance(value, str) and value.startswith(ENC_PREFIX):
                    try:
                        same = self._bare(value)[1]
                    except ValueError:  # the key it was saved with is gone; `eyetable secrets status` says so
                        continue
                    if same not in alike:
                        alike[same] = []
                        own.append({"used_by": alike[same]})
                    alike[same].append(here)
        today = dt.datetime.now(dt.timezone.utc).date()
        rows = [{**{k: r[k] for k in ("name", "note", "expires_on", "changed_at", "changed_by")}, "used_by": used.get(r["name"], []),
                 "expires": None if r["expires_on"] is None else "expired" if r["expires_on"] < today else
                 "soon" if (r["expires_on"] - today).days <= EXPIRES_SOON_DAYS else "later"} for r in self.store.list_saved()]
        return {"secrets": rows, "own": sorted(own, key=lambda o: (-len(o["used_by"]), o["used_by"][0]["name"]))}

    def _config(self, kind: str, name: str) -> dict[str, Any]:
        found = next((c for k, n, c in self._users(self.store) if (k, n) == (kind, name)), None)
        if found is None:
            raise SavedSecretError(f"there's no {kind} named {name}", 404)
        return found

    def add(self, name: str, value: str | None, note: str | None, expires_on: dt.date | None, who: str | None,
            origin: dict[str, str] | None = None) -> dict[str, Any]:
        """Save a secret under a name; with `origin` ({"kind", "name", "place"}), the one kept there, which that place and
        every other holding the same one then use from here."""
        name = (name or "").strip().lower()
        if not NAME.match(name):
            raise SavedSecretError("the name is lowercase letters, digits and _, starting with a letter (64 at most)")
        if self.store.saved_value(name) is not None:
            raise SavedSecretError(f"there's already a saved secret named {name}", 409)
        if origin:
            held = dict(places(self._config(origin["kind"], origin["name"]))).get(origin["place"])
            if not (isinstance(held, str) and held.startswith(ENC_PREFIX)):
                raise SavedSecretError(f"{origin['name']} keeps no secret of its own there", 409)
            value = self._bare(held)[1]
        if not value or not value.strip():
            raise SavedSecretError("enter the password, key or token")
        self.store.save_saved(name, value=encrypt_secret(value, self._key()), note=note or None, expires_on=expires_on, who=who, new=True)
        moved = []
        if origin:
            for kind, user, config in self._users(self.store):
                changed = config
                for place, held in places(config):
                    if not (isinstance(held, str) and held.startswith(ENC_PREFIX)):
                        continue
                    try:
                        scheme, bare = self._bare(held)
                    except ValueError:
                        continue
                    if bare == value:
                        changed = put(changed, place, ref(name, scheme))
                if changed is not config:
                    self.store.replace_config(kind, user, config, changed)
                    moved.append(user)
        return {"name": name, "used_by": moved}

    def change(self, name: str, value: str | None, note: str | None, expires_on: dt.date | None, who: str | None) -> dict[str, Any]:
        """Replace a value (blank keeps it), and its note and expiry date. Everything using it has the new one at once."""
        if self.store.saved_value(name) is None:
            raise SavedSecretError(f"there's no saved secret named {name}", 404)
        self.store.save_saved(name, value=encrypt_secret(value, self._key()) if value and value.strip() else None, note=note or None,
                              expires_on=expires_on, who=who)
        used = [(k, n) for k, n, c in self._users(self.store) if name in used_in(c).values()]
        self.store.forget_connections([n for k, n in used if k == "destination"])
        return {"name": name, "used_by": [n for _, n in used]}

    def remove(self, name: str) -> dict[str, Any]:
        if self.store.saved_value(name) is None:
            raise SavedSecretError(f"there's no saved secret named {name}", 404)
        used = [n for _, n, c in self._users(self.store) if name in used_in(c).values()]
        if used:
            raise SavedSecretError(f"{name} is used by {', '.join(used)}; give {'it' if len(used) == 1 else 'them'} another password or key first", 409)
        self.store.delete_saved(name)
        return {"removed": name}
