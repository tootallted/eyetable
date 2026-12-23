"""The secrets eyetable keeps, and the key that opens them.

Passwords, tokens, API keys and certificates are kept in the core database, encrypted
with EYETABLE_SECRET_KEY, which stays outside it (.env). This module does two things:

  * Replaces that key (`eyetable secrets new-key`, then `eyetable secrets rotate`).
    While EYETABLE_SECRET_KEY_OLD holds the key before it, both open what's stored
    and new secrets use the new one. `rotate` encrypts everything again with the new
    key in one transaction, and the old key can then be deleted.
  * Reports what's stored under which key (`eyetable secrets status`). No secret,
    and no key, is ever shown.

Which environment settings a source may use as ${NAME} is kept in eyetable.source_env
(CoreStore.approved_env; credentials.OWN_SETTINGS are never allowed).
"""

from __future__ import annotations

import hashlib
from typing import Any, Callable, Iterator

import sqlalchemy as sa

from eyetable.credentials import ENC_PREFIX, KEY_SETTING, OLD_KEY_SETTING, SecretKeyError, env_refs, fernet, own_setting
from eyetable.store import CoreStore

# Columns holding a bare encrypted value, without the eyetable-enc: that marks one everywhere else
BARE = {("google_connection", "refresh_token"), ("entra_cache", "cache")}
SERVED_KEY = "served_key"  # server_state: the fingerprint of the key the web server last started with


class VaultError(ValueError):
    pass


def fingerprint(keys: str | None) -> str | None:
    """Tells one key from another without giving it away: a hash of the key now in use."""
    if not keys:
        return None
    return hashlib.sha256(b"eyetable key:" + keys.split(",")[0].strip().encode()).hexdigest()[:16]


def note_served(store: CoreStore, keys: str | None) -> None:
    """The web server is starting with these keys (rotate checks it knows the new one)."""
    store.set_state(SERVED_KEY, fingerprint(keys) or "")


def _walk(value: Any, change: Callable[[str], str]) -> Any:
    """A copy of `value` with `change` applied to every encrypted string in it."""
    if isinstance(value, str) and value.startswith(ENC_PREFIX):
        return ENC_PREFIX + change(value[len(ENC_PREFIX):])
    if isinstance(value, dict):
        return {k: _walk(v, change) for k, v in value.items()}
    if isinstance(value, list):
        return [_walk(v, change) for v in value]
    return value


def _stored(store: CoreStore, conn: sa.Connection, lock: bool = False) -> Iterator[tuple[sa.Table, sa.Column, Any, str]]:
    """Every value of eyetable's own tables that holds something encrypted: (table, column, row, where).
    All text and JSON columns are looked at, so one added later isn't missed."""
    for table in store.metadata.sorted_tables:
        ids = list(table.primary_key.columns)
        for col in table.columns:
            bare = (table.name, col.name) in BARE
            if not bare and not isinstance(col.type, (sa.Text, sa.JSON)):
                continue
            query = sa.select(*ids, col.label("held")).where(col.is_not(None))
            if not bare:
                query = query.where(sa.cast(col, sa.Text).like(f"%{ENC_PREFIX}%"))
            if lock:  # nobody changes the value between reading it and writing it back
                query = query.with_for_update()
            for row in conn.execute(query).all():
                yield table, col, row, f"{table.name} {' / '.join(str(v) for v in row[:len(ids)])}"


def _each(table: sa.Table, col: sa.Column, held: Any, change: Callable[[str], str]) -> Any:
    return change(held) if (table.name, col.name) in BARE else _walk(held, change)


def survey(store: CoreStore, keys: str | None) -> list[dict[str, Any]]:
    """What's stored, place by place: how many secrets the current key opens, how many need an old
    one, and how many nothing opens."""
    from cryptography.fernet import InvalidToken

    current, every = fernet((keys or "").split(",")[0].strip()), fernet(keys)
    out = []
    with store.db.connect() as conn:
        for table, col, row, where in _stored(store, conn):
            counts = {"where": where, "current": 0, "old": 0, "unreadable": 0}

            def count(token: str) -> str:
                for name, f in (("current", current), ("old", every)):
                    try:
                        f.decrypt(token.encode())
                    except InvalidToken:
                        continue
                    counts[name] += 1
                    return token
                counts["unreadable"] += 1
                return token

            _each(table, col, row.held, count)
            if counts["current"] or counts["old"] or counts["unreadable"]:
                out.append(counts)
    return out


def rotate(store: CoreStore, keys: str | None, force: bool = False) -> int:
    """Encrypt every stored secret that an old key opens with the current one. All of them or none:
    if anything can't be read, nothing changes. Returns how many were encrypted again.

    The web server must have been restarted with the new key first, or it couldn't open what this
    writes; `force` skips that check."""
    from cryptography.fernet import InvalidToken

    if not keys:
        raise SecretKeyError(f"{KEY_SETTING} is not set (.env)")
    served = store.get_state(SERVED_KEY)
    if served != fingerprint(keys) and not force:
        raise VaultError("the eyetable server hasn't been started with the new key yet, so it couldn't open the secrets "
                         "afterwards. Restart eyetable, then run this again. Nothing was changed.")
    current, every = fernet(keys.split(",")[0].strip()), fernet(keys)
    unreadable: list[str] = []
    done = 0
    with store.db.begin() as conn:
        for table, col, row, where in list(_stored(store, conn, lock=True)):
            changed = 0

            def again(token: str) -> str:
                nonlocal changed
                try:
                    current.decrypt(token.encode())
                    return token
                except InvalidToken:
                    pass
                try:
                    plain = every.decrypt(token.encode())
                except InvalidToken:
                    if where not in unreadable:
                        unreadable.append(where)
                    return token
                changed += 1
                return current.encrypt(plain).decode()

            value = _each(table, col, row.held, again)
            if changed:
                ids = list(table.primary_key.columns)
                conn.execute(sa.update(table).where(*(c == v for c, v in zip(ids, row))).values({col.name: value}))
                done += changed
        if unreadable:
            raise VaultError(f"these hold a secret that neither {KEY_SETTING} nor {OLD_KEY_SETTING} opens: "
                             f"{', '.join(unreadable)}. Add the key they were saved with to {OLD_KEY_SETTING}, or enter "
                             "or remove those secrets again. Nothing was changed.")
    return done


def refused_env(store: CoreStore) -> dict[str, list[str]]:
    """The sources whose ${NAME} references won't be filled in: name -> the settings refused."""
    approved = store.approved_env()
    out = {}
    for src in store.list_sources():
        refused = sorted(n for n in env_refs(src.config) if own_setting(n) or n not in approved)
        if refused:
            out[src.name] = refused
    return out
