"""Promoting work from one of a customer's tenants to the next: dev to test, test to prod.

What goes is how the data is moved and shaped: sources, their tables' columns, keys and settings, tags, groups
and their schedules, models, and saved views and procedures. What stays is everything that's a stage's own:

  * its data. Nothing here loads, replaces, empties or drops a table; a table there only gains columns, or has
    one widened. Its natural key and history are kept too.
  * where each source reads. A stage reads its own database, API, folder, file or sheet (its "place"), which can
    be set before the source gets there. It's used from then on, whatever is promoted.
  * its passwords and keys, its people and what they may see, and whether a group that's already there is switched on.

This is the one thing that looks at two tenants at once, so it's only for someone who may change both: see
`Tenants.promotion`. A tenant's own eyetable still has no way to reach another.

`plan` compares and says what would happen; `promote` does the picked items. Anything that wouldn't be seamless
is an issue on its item: "stop" (it can't go until that's put right) or "look" (it goes, and this is worth knowing).
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import threading
import urllib.parse
from typing import Any

from eyetable import curl, dbconnect, filesets, gsheets, keys, modeling, msfiles, saved, targets
from eyetable.connectors.file import DATASET_KEY
from eyetable.credentials import ENC_PREFIX, decrypt_secrets, encrypt_secret, env_refs
from eyetable.schedule import describe
from eyetable.store import HISTORY_COLUMNS, ID_COLUMN, META_COLUMNS, _TableWriter, kind_of
from eyetable.types import merge_kinds

log = logging.getLogger(__name__)

STOP, LOOK = "stop", "look"
OURS = {ID_COLUMN, *META_COLUMNS, *HISTORY_COLUMNS}
# What of a source's config is its content, not its connection. The rest of a database source's is its connection.
DB_CONTENT = ("tables", "schema", "table", "kind", "destination")
API_CONTENT = ("pagination", "records_path", "statements", "timeout", "probe")
WHERE_FILE, WHERE_SHEET = ("folder", "pattern"), ("spreadsheet_id", "published", "url", "file_title", "tab_title", "provider")


class PromoteError(ValueError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


class Stop(Exception):
    """A source can't go yet: what's missing, and what to do."""

    def __init__(self, text: str, todo: str):
        super().__init__(text)
        self.issue = issue(STOP, text, todo)


def issue(level: str, text: str, todo: str = "") -> dict[str, str]:
    return {"level": level, "text": text, "todo": todo}


def _names(values: Any) -> str:
    return ", ".join(sorted(map(str, values)))


class Side:
    """One tenant's eyetable, as promotion uses it."""

    def __init__(self, tenant: dict[str, Any], app: Any):
        self.id, self.label, self.name = tenant["id"], tenant["label"], tenant["name"]
        s = app.state
        self.store, self.engine, self.author = s.store, s.engine, s.author
        self.groups, self.queue, self.check_model = s.group_runner, s.load_queue, s.check_model

    @property
    def key(self) -> str | None:
        return self.engine.secret_key

    def sources(self) -> dict[str, Any]:
        return {s.name: s for s in self.store.list_sources()}

    def objects(self) -> dict[str, Any]:
        if self.author is None or self.author.problem:
            return {}
        return {o.name: self.author.definition(o.name) for o in self.author.objects() if o.kind in ("view", "procedure")}

    def aliases(self) -> dict[str, str]:
        """{a name SQL may use for a table (lowercase): the source that loads it}."""
        out = {}
        for s in self.store.list_sources():
            out[s.name] = s.name
            for ref in targets.tables(s):
                out[ref.lower()] = out[ref.split(".")[-1].lower()] = s.name
                view = self.store.current_view(ref)
                out[view.lower()] = out[view.split(".")[-1].lower()] = s.name
        return out

    def loading(self, source: str) -> bool:
        return any(i["source"] == source and i["status"] in ("queued", "running", "waiting") for i in self.queue.list())


# -- where a source reads ----------------------------------------------------------------


def place(type_: str, config: dict[str, Any]) -> str:
    """Where a source reads, in words and without secrets."""
    c = config or {}
    if type_ == "dbtable":
        return c.get("label") or "a database"
    if type_ == "curl":
        url = curl.stored_request(c)["url"]
        return urllib.parse.urlsplit(url).netloc or url
    if type_ == "file":
        return f"{c.get('folder', '')} \u2192 {c['pattern']}" if c.get("pattern") else "files loaded on the page"
    if type_ == "gsheet":
        return " / ".join(x for x in (c.get("file_title") or c.get("url"), c.get("tab_title")) if x)
    return type_


def _is_secret(value: Any) -> bool:
    return isinstance(value, str) and value.startswith((ENC_PREFIX, saved.PREFIX))


def _holds(value: Any, test: Any) -> bool:
    if isinstance(value, dict):
        return any(_holds(v, test) for v in value.values())
    if isinstance(value, list):
        return any(_holds(v, test) for v in value)
    return test(value)


def _usable(config: dict[str, Any], b: Side) -> bool:
    """Whether every secret in a config is one the other tenant can open: a saved one it has too, by that name."""
    return not _holds(config, lambda v: isinstance(v, str) and (v.startswith(ENC_PREFIX) or bool(
        (found := saved.read(v)) and b.store.saved_value(found[0]) is None)))


def carry_secrets(config: dict[str, Any], a: Side, b: Side) -> dict[str, Any]:
    """A connection with its secrets re-encrypted for the other tenant: only when someone asks for the very same one."""
    if env_refs(config):
        raise PromoteError(f"it uses a setting of the server (${{{_names(env_refs(config))}}}), which another tenant can't; type its connection instead")

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        if not isinstance(value, str):
            return value
        found = saved.read(value)
        if found and b.store.saved_value(found[0]) is not None:
            return value  # it has one of its own by that name
        if found:
            held = a.store.saved_value(found[0])
            if held is None:
                raise PromoteError(f"it uses the saved secret {found[0]}, which no longer exists")
            return encrypt_secret(found[1] + decrypt_secrets(held, a.key), b.key)
        return encrypt_secret(decrypt_secrets(value, a.key), b.key) if value.startswith(ENC_PREFIX) else value
    return walk(config)


def _typed(value: str, held: str, whose: Side, b: Side) -> str:
    """A key as typed, encrypted for tenant b; "Bearer " goes in front if that's how the one it stands for (`held`) is."""
    read = saved.read(held)
    scheme = read[1] if read else curl.auth_scheme(decrypt_secrets(held, whose.key))
    return encrypt_secret((scheme if scheme and not curl.auth_scheme(value) else "") + value.strip(), b.key)


def _secrets_by_place(config: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for s in curl.secret_places(config):
        out.setdefault(s["where"], []).append(s["name"])
    return out


def _at(url: str, address: str) -> str:
    """A request's URL at another address: its path and parameters stay."""
    new = urllib.parse.urlsplit(address if "://" in address else "https://" + address)
    if new.scheme not in ("http", "https") or not new.netloc or "@" in new.netloc:
        raise PromoteError(f"{address} isn't an address like https://api.example.com")
    return urllib.parse.urlunsplit(urllib.parse.urlsplit(url)._replace(scheme=new.scheme, netloc=new.netloc))


def new_place(src: Any, now: dict[str, Any] | None, there: bool, given: dict[str, Any], a: Side, b: Side) -> tuple[dict[str, Any], bool]:
    """(the connection of `src` in tenant b as someone has just given it, whether it's a request of its own).
    `now`: its connection there today, if it has one; `there`: whether that's because the source itself is there."""
    if given.get("same"):
        return carry_secrets({k: v for k, v in src.config.items() if src.type != "dbtable" or k not in DB_CONTENT}, a, b), False
    typed = {k: v for k, v in given.items() if k not in ("same", "test") and v}
    if env_refs(typed):
        raise PromoteError("a server setting (${NAME}) can't be used here; type the value, which is kept encrypted")
    if src.type == "dbtable":
        c = {k: v for k, v in (now or {}).items()}
        if given.get("connection"):
            p = dbconnect.prepare(given["connection"], b.key)
            c = {**p.config, "label": p.label, **{k: c[k] for k in ("jump", *DB_CONTENT) if k in c},
                 **({"password": c["password"]} if c.get("password") and "password" not in p.config else {})}
        elif not now:
            c = {k: v for k, v in src.config.items() if k not in (*DB_CONTENT, "password", "jump")}
            if not given.get("password"):
                raise PromoteError("give the connection string of its database here, or its password if it's the same database")
        if given.get("password"):
            c["password"] = encrypt_secret(given["password"], b.key)
        if given.get("jump") is not None:
            c.pop("jump", None)
            if given["jump"]:
                if given["jump"] not in {j.name for j in b.store.list_jump_hosts()}:
                    raise PromoteError(f"{b.label} has no jump box named {given['jump']}")
                c["jump"] = given["jump"]
        if given.get("schema"):
            c["place_schema"] = given["schema"].strip()
        return c, False
    if src.type == "curl":
        if given.get("command"):
            _, c, _ = curl.prepare(given["command"], b.key)
            return c, True
        c = copy.deepcopy(now or {**src.config, "variables": {}})
        request = curl.stored_request(c)
        if now and not there:  # only kept until it's promoted: made from tenant a's request as it is today
            c = copy.deepcopy({**src.config, "variables": {}, **({"client_cert": now["client_cert"]} if now.get("client_cert") else {})})
            request, was = curl.stored_request(c), curl.stored_request(now)
            request["url"] = _at(request["url"], "://".join(urllib.parse.urlsplit(was["url"])[:2]))
            have = _secrets_by_place(now)
            for said, names in _secrets_by_place(src.config).items():
                c["variables"].update({n: now["variables"][h] for n, h in zip(names, have.get(said, []))})
        if given.get("address"):
            request["url"] = _at(request["url"], given["address"])
            if not now or urllib.parse.urlsplit(request["url"]).netloc != urllib.parse.urlsplit(curl.stored_request(now)["url"]).netloc:
                c.pop("client_cert", None)  # a certificate is for the address it was given with
        elif not now and not given.get("secrets"):
            raise PromoteError("give the address of its API here, its keys, or a whole curl command")
        where = _secrets_by_place(c if there else src.config)
        for said, value in (given.get("secrets") or {}).items():
            if said not in where:
                raise PromoteError(f"the request has no {said}")
            for name in where[said] if value else ():
                mine = name in c["variables"]
                c["variables"][name] = _typed(value, c["variables"][name] if mine else src.config["variables"][name], b if mine else a, b)
        return c, False
    if src.type == "file":
        c = {k: v for k, v in (now or {}).items()}
        if given.get("uploads"):
            return {k: v for k, v in c.items() if k not in WHERE_FILE}, False
        folder, pattern = given.get("folder") or c.get("folder", ""), given.get("pattern") or c.get("pattern") or src.config.get("pattern", "")
        c.update(folder=str(filesets.check_folder(folder, b.engine.server_files)), pattern=filesets.check_pattern(pattern))
        return c, False
    if src.type == "gsheet":
        url, tab = given.get("url") or (now or {}).get("url"), given.get("tab") or (now or src.config).get("tab_title")
        if not url:
            raise PromoteError("give the link to its sheet or workbook here")
        if msfiles.is_microsoft_url(url):
            where = {"spreadsheet_id": msfiles.share_id(url), "published": False, "url": url, "provider": "microsoft"}
        else:
            sheet, published = gsheets.parse_sheet_url(url)
            where = {"spreadsheet_id": sheet, "published": published, "url": gsheets.sheet_link(sheet, published)}
        same = (now or {}).get("spreadsheet_id") == where["spreadsheet_id"]
        return {**where, "file_title": now["file_title"] if same and now.get("file_title") else url, "tab_title": tab}, False
    raise PromoteError(f"a {src.type} source can't be given a place of its own")


# -- one source's config, as it would be in the next tenant ------------------------------------


def merged(src: Any, there: Any, a: Side, b: Side) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """(the config `src` would have in tenant b, what's worth knowing about it): the content is a's, the connection is b's."""
    if there is not None and there.type != src.type:
        raise Stop(f"{b.name} has another kind of source named {src.name}.", "Rename one of them, then compare again.")
    row = b.store.get_place(src.name) or {}
    own = bool(row.get("own"))
    base = there.config if there is not None else row.get("config")
    looks: list[dict[str, str]] = []
    if base is None:
        base = _borrowed(src, a, b, looks)
        own = False
    if src.type == "dbtable":
        out = _merged_db(src, there, base, a, b, looks)
    elif src.type == "curl":
        out = _merged_api(src, base, own, (row.get("config") or {}).get("ahead") or {}, a, b, looks)
    else:
        where = {"file": WHERE_FILE, "gsheet": WHERE_SHEET}.get(src.type, ())
        out = {**{k: v for k, v in src.config.items() if k not in where}, **{k: base[k] for k in where if k in base}}
        if not where and there is not None:
            out = {**src.config, **{k: v for k, v in there.config.items() if _holds(v, _is_secret)}}
    if src.type != "dbtable":
        for k in ("target", "destination"):  # its table stays the one its data is in
            out.pop(k, None)
            if there is not None and k in there.config:
                out[k] = there.config[k]
            elif there is None and k in src.config:
                out[k] = src.config[k]
        if there is not None and (mine := targets.table_for(there)) != targets.table_for(src):
            looks.append(_renamed(mine, targets.table_for(src), a, b))
    if there is None and out.get("destination"):
        dest = out["destination"]
        if b.store.get_destination(dest) is None:
            raise Stop(f"It loads into the destination {dest}, which {b.name} doesn't have.",
                       f"Add a destination named {dest} in {b.name}, then compare again.")
    return out, looks


def _renamed(there: str, here: str, a: Side, b: Side) -> dict[str, str]:
    return issue(LOOK, f"Its table is {there} in {b.name} and {here} in {a.name}. It keeps its name there, so its data and history stay.",
                 f"To make them the same, rename it in {b.name}.")


def _borrowed(src: Any, a: Side, b: Side, looks: list[dict[str, str]]) -> dict[str, Any]:
    """The connection for a source nobody has given a place in tenant b: a's own, if it can be used there."""
    set_it = f"Set where it reads in {b.name}."
    c = {k: v for k, v in src.config.items() if src.type != "dbtable" or k not in DB_CONTENT}
    if src.type == "file" and not c.get("pattern"):
        looks.append(issue(LOOK, f"It holds files loaded on the page in {a.name}, which don't go along.",
                           f"Load {b.name}'s own file into it afterwards, or give it a folder there."))
        return {}
    if env_refs(c):
        raise Stop(f"It connects with a setting of the server, which {b.name} can't use.", set_it)
    if not _usable(c, b):
        raise Stop(f"{b.name} has no password or key for it yet. {a.name}'s isn't copied unless you say so.", set_it)
    if c.get("jump") and c["jump"] not in {j.name for j in b.store.list_jump_hosts()}:
        raise Stop(f"It goes through the jump box {c['jump']}, which {b.name} doesn't have.", f"Add it in {b.name}, or set where the source reads there.")
    if src.type == "file":
        try:
            filesets.check_folder(c.get("folder", ""), b.engine.server_files)
        except filesets.FileSetProblem as exc:
            raise Stop(f"{b.name} can't read {a.name}'s folder: {exc}.", set_it) from None
    looks.append(issue(LOOK, f"It reads the same place as {a.name}: {place(src.type, src.config)}.",
                       f"If {b.name} should read its own, set that first."))
    return c


def _merged_db(src: Any, there: Any, base: dict[str, Any], a: Side, b: Side, looks: list[dict[str, str]]) -> dict[str, Any]:
    theirs = {i["key"]: i for i in dbconnect.db_tables(there.config)} if there is not None else {}
    refs = {e["key"]: e["ref"] for e in targets.entries(there)} if there is not None else {}
    # the schema dbo here may be called something else at that stage
    schemas = {i["schema"]: theirs[i["key"]]["schema"] for i in dbconnect.db_tables(src.config) if i["key"] in theirs}
    items = []
    for i, e in zip(dbconnect.db_tables(src.config), targets.entries(src)):
        now = theirs.pop(i["key"], None)
        item = {**i, "schema": base["place_schema"] if base.get("place_schema") and now is None else schemas.get(i["schema"], i["schema"])}
        if now is not None:
            item["name"] = now["name"]
            for k in ("target", "split"):
                if k in now:
                    item[k] = now[k]
                elif k == "target":
                    item.pop(k, None)
            if refs[i["key"]] != e["ref"]:
                looks.append(_renamed(refs[i["key"]], e["ref"], a, b))
        items.append(item)
    if theirs:
        left = [f"{i['schema']}.{i['table']}" for i in theirs.values()]
        looks.append(issue(LOOK, f"{b.name} also loads {_names(left)}, which {a.name} doesn't. Nothing is taken out, so it goes on loading.",
                           f"Take it out under Tables in {b.name} if it isn't wanted there; that deletes its loaded copy."))
    items += theirs.values()
    connection = {k: v for k, v in base.items() if k not in (*DB_CONTENT, "place_schema")}
    destination = (there if there is not None else src).config.get("destination")
    if connection.get("entra") and there is None:
        looks.append(issue(LOOK, "Its database wants a Microsoft sign-in.", f"Sign in for it in {b.name}, on the source's page, before its first load."))
    one = len(items) == 1 and items[0]["key"] == DATASET_KEY and "tables" not in src.config and (there is None or "tables" not in there.config)
    return {**connection, "schema": items[0]["schema"], "table": items[0]["table"], "kind": items[0].get("kind", "table"),
            **({} if one else {"tables": items}), **({"destination": destination} if destination else {})}


def _merged_api(src: Any, base: dict[str, Any], own: bool, ahead: dict[str, str], a: Side, b: Side, looks: list[dict[str, str]]) -> dict[str, Any]:
    if own:
        out = {**{k: v for k, v in base.items() if k not in API_CONTENT}, **{k: copy.deepcopy(src.config[k]) for k in API_CONTENT if k in src.config}}
        if out.get("statements"):
            try:
                out["statements"] = curl.clean_statements(out, out["statements"])
            except ValueError as exc:
                raise Stop(f"{b.name} has a request of its own, which {a.name}'s set of statements doesn't fit: {exc}.",
                           f"Give {b.name} a request with the same parts, or only its address.") from None
        if curl.components(out)["path"] != curl.components(src.config)["path"]:
            looks.append(issue(LOOK, f"{b.name} has a whole request of its own, so changes to {a.name}'s request don't reach it."))
        return out
    out = copy.deepcopy({k: v for k, v in src.config.items() if k != "client_cert"})
    ours, theirs = curl.stored_request(out), curl.stored_request(base)
    ours["url"] = _at(ours["url"], "://".join(urllib.parse.urlsplit(theirs["url"])[:2]))
    # its own keys, matched by where in the request each goes: a's are numbered as a's request happens to be
    have, given = _secrets_by_place(base), {}
    for where, names in _secrets_by_place(src.config).items():
        for name, mine in zip(names, [*(base["variables"].get(n) for n in have.get(where, [])), *([None] * len(names))]):
            held = src.config["variables"][name]
            mine = mine or ahead.get(where)
            if mine is None and (found := saved.read(held)) and b.store.saved_value(found[0]) is not None:
                mine = held
            if mine is None:
                raise Stop(f"{b.name} has no value for {where}.", f"Set where it reads in {b.name}, with its own key.")
            given[name] = mine
    out["variables"] = given
    if base.get("client_cert") and curl.covers(base["client_cert"], ours["url"]):
        out["client_cert"] = base["client_cert"]
    elif src.config.get("client_cert"):
        looks.append(issue(LOOK, f"It sends a client certificate, and {b.name} has none for it.", f"Add one on the source's page in {b.name} before its first load."))
    return out


# -- comparing ---------------------------------------------------------------------------------


def _columns(side: Side, ref: str) -> dict[str, str] | None:
    """{column: kind} of a loaded table, eyetable's own left out; None if it isn't there."""
    if not side.store.table_exists(ref):
        return None
    return {c["name"]: kind_of(c["type"]) for c in side.store.columns(ref) if c["name"] not in OURS}


def _pairs(src: Any, config: dict[str, Any]) -> list[tuple[str, str, bool]]:
    """(a's table, b's table) for each of a source's tables."""
    will = type(src)(**{**{f: getattr(src, f) for f in src.__dataclass_fields__}, "config": config})
    theirs = {e["key"]: e["ref"] for e in targets.entries(will)}
    return [(e["ref"], theirs[e["key"]]) for e in targets.entries(src)]


def _table_changes(here: str, there: str, new: bool, a: Side, b: Side) -> tuple[list[str], list[dict[str, str]]]:
    """What a table there would get, and what it would keep that differs."""
    changes, looks = [], []
    mine, theirs = _columns(a, here), _columns(b, there)
    if new and theirs is not None:
        raise Stop(f"{b.name} already has a table named {there}, which this source would replace.", "Rename or remove one of them, then compare again.")
    if mine is None:
        looks.append(issue(LOOK, f"{here} hasn't been loaded in {a.name}, so its columns aren't known yet.", f"They come with its first load in {b.name}."))
    elif theirs is None:
        changes.append(f"makes the table {there}, empty, with {len(mine)} column{'s' if len(mine) != 1 else ''}")
    else:
        added = [f"{c} ({k})" for c, k in mine.items() if c not in theirs]
        if added:
            changes.append(f"adds to {there}: {', '.join(added)}")
        for c, k in mine.items():
            wide = merge_kinds(theirs[c], k) if c in theirs else k
            if c in theirs and wide != theirs[c]:
                changes.append(f"{there}: {c} becomes {wide} (it's {theirs[c]})")
                if wide != k:
                    looks.append(issue(LOOK, f"{c} is {k} in {a.name} and {theirs[c]} in {b.name}, so it has to become {wide} to hold both.",
                                       "Check that the two stages' sources give the same thing in it."))
        gone = [c for c in theirs if c not in mine]
        if gone:
            looks.append(issue(LOOK, f"{there} has {_names(gone)} in {b.name} and not in {a.name}. {'They stay' if len(gone) > 1 else 'It stays'}, with what's in {'them' if len(gone) > 1 else 'it'}.",
                               f"{a.name}'s source doesn't give {'them' if len(gone) > 1 else 'it'}. If the column was renamed at the source, new rows have it under the new name only."))
    settings, differ = _setting_changes(here, there, a, b)
    return changes + settings, looks + differ


def _key(side: Side, ref: str) -> list[str]:
    return (side.store.get_table_key(ref) or {}).get("key") or []


def _setting_changes(here: str, there: str, a: Side, b: Side) -> tuple[list[str], list[dict[str, str]]]:
    changes, looks = [], []
    mine, theirs = _key(a, here), _key(b, there)
    if mine and not theirs:
        changes.append(f"{there} gets the natural key {' + '.join(mine)}, and keeps history from then on")
    elif theirs and mine != theirs:
        looks.append(issue(LOOK, f"{there} is matched by {' + '.join(theirs)} in {b.name}" + (f" and by {' + '.join(mine)} in {a.name}" if mine else f", and by nothing in {a.name}")
                           + ". It's left as it is, because changing it would end the table's history.", f"If it should change, do that in {b.name}."))
    column = a.store.get_increment(here)
    if column and column != b.store.get_increment(there):
        changes.append(f"{there} loads incrementally by {column}")
    if (here in a.store.hidden()) != (there in b.store.hidden()):
        changes.append(f"{there} is {'hidden, so loads skip it' if here in a.store.hidden() else 'no longer hidden'}")
    return changes, looks


def _source_item(src: Any, there: Any, a: Side, b: Side, tags: tuple[dict, dict]) -> dict[str, Any]:
    item = _item("source", src.name, there is None)
    row = b.store.get_place(src.name) or {}
    shown = there.config if there is not None else row.get("config")
    item.update(type=src.type, reads={"here": place(src.type, src.config), "there": place(src.type, shown) if shown is not None else None},
                secrets=list(_secrets_by_place(src.config)) if src.type == "curl" else [])
    try:
        config, looks = merged(src, there, a, b)
        changes = []
        if there is not None and config != there.config:
            changes += _config_changes(src, there.config, config)
        for here, ref in _pairs(src, config):
            known = there is not None and ref in targets.tables(there)
            more, also = _table_changes(here, ref, not known, a, b)
            changes, looks = changes + more, looks + also
        mine, theirs = set(tags[0].get(src.name, [])), set(tags[1].get(src.name, []))
        if mine - theirs:
            changes.append("gets " + _names(f"#{t}" for t in mine - theirs))
            if there is not None:
                looks.append(issue(LOOK, f"Anyone in {b.name} who sees {_names(f'#{t}' for t in mine - theirs)} will see it from now on."))
        item.update(changes=changes, issues=looks)
        if not item["new"] and not changes:
            item["state"] = "same"
    except Stop as exc:
        item["issues"] = [exc.issue]
    except (ValueError, KeyError) as exc:
        item["issues"] = [issue(STOP, f"It couldn't be compared: {exc}.")]
    return item


def _config_changes(src: Any, old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    if src.type == "dbtable":
        was = {i["key"]: i for i in dbconnect.db_tables(old)}
        out = [f"starts loading {i['schema']}.{i['table']}" for i in dbconnect.db_tables(new) if i["key"] not in was]
        return out + [f"{i['key']} reads {i['schema']}.{i['table']} (it reads {was[i['key']]['schema']}.{was[i['key']]['table']})"
                      for i in dbconnect.db_tables(new) if i["key"] in was and (i["schema"], i["table"]) != (was[i["key"]]["schema"], was[i["key"]]["table"])] \
            or ["how it reads its tables"]
    if src.type == "curl":
        def bare(c: dict[str, Any]) -> str:  # which number a secret has says nothing
            return re.sub(r"\{\{secret_\d+\}\}", "*", json.dumps(curl.stored_request(c), sort_keys=True))
        said = {"pagination": "how it pages", "records_path": "where its rows are", "statements": "its set of statements", "timeout": "how long it waits"}
        return (["its request"] if bare(old) != bare(new) else []) + [t for k, t in said.items() if old.get(k) != new.get(k)]
    return ["how it's read"]


def _item(kind: str, name: str, new: bool) -> dict[str, Any]:
    return {"id": f"{kind}:{name}", "kind": kind, "name": name, "new": new, "state": "new" if new else "changed", "changes": [], "issues": [], "needs": []}


def _needs(refs: set[str], a_names: dict[str, str], views: Any, b_names: dict[str, str], b_views: Any, itself: str = "") -> list[str]:
    """The sources and views some SQL reads that aren't in tenant b yet."""
    out = set()
    for ref in refs:
        low = ref.lower()
        name = low.split(".")[-1]
        if name in views and (low == name and low not in a_names or "views" in low.split(".")[0]):
            if name not in b_views and name != itself:
                out.add(f"view:{name}")
        elif low in a_names or name in a_names:
            source = a_names.get(low) or a_names[name]
            if source not in b_names.values():
                out.add(f"source:{source}")
    return sorted(out)


def _refs(sql: str, dialect: str) -> set[str]:
    try:
        return modeling.table_refs(sql, dialect)
    except Exception:
        return set()


def _same_sql(x: str, y: str) -> bool:
    return " ".join(x.split()).rstrip("; ") == " ".join(y.split()).rstrip("; ")


def plan(a: Side, b: Side) -> dict[str, Any]:
    """Everything tenant a has, against tenant b: what each would change there, and what wouldn't be seamless."""
    items: list[dict[str, Any]] = []
    a_src, b_src = a.sources(), b.sources()
    tags = a.store.tags_by_source(), b.store.tags_by_source()
    for name, src in a_src.items():
        items.append(_source_item(src, b_src.get(name), a, b, tags))

    a_names, b_names, a_views, b_views = a.aliases(), b.aliases(), a.objects(), b.objects()
    dialect = a.store.db.dialect.name
    for name, v in a_views.items():
        there = b_views.get(name)
        item = _item("view", name, there is None)
        item["type"] = v["kind"]
        body = re.split(r"\sAS\n", v["sql"], maxsplit=1)[-1] if v["kind"] == "view" else ""  # (a procedure isn't one query)
        item["needs"] = _needs(_refs(body, dialect), a_names, a_views, b_names, b_views, name)
        if b.author is None or b.author.problem:
            item["issues"].append(issue(STOP, f"{b.name} isn't set up to save views and procedures."))
        elif there is not None and there["kind"] != v["kind"]:
            item["issues"].append(issue(STOP, f"{name} is a {there['kind']} in {b.name} and a {v['kind']} in {a.name}."))
        elif there is not None and _same_sql(there["sql"], v["sql"]):
            item["state"] = "same"
        else:
            item["changes"] = ["its SQL is replaced" if there else f"adds the {v['kind']}"]
        items.append(item)

    b_models = {m.name: m for m in b.store.list_models()}
    for m in a.store.list_models():
        there = b_models.get(m.name)
        item = _item("model", m.name, there is None)
        if m.destination == "eyetable":
            item["needs"] = _needs(_refs(m.sql, dialect), a_names, a_views, b_names, b_views)
        elif b.store.get_destination(m.destination) is None:
            item["issues"].append(issue(STOP, f"It's on the destination {m.destination}, which {b.name} doesn't have.", f"Add a destination named {m.destination} there first."))
        limits = _names(m.limit_by or [])
        if there is None or not _same_sql(there.sql, m.sql) or there.destination != m.destination:
            item["changes"] = ["its SQL is replaced" if there else "adds the model"]
            if there is None and limits:
                item["changes"].append(f"limits rows by {limits}")
                item["issues"].append(issue(LOOK, f"It limits rows by {limits}. Who sees which rows isn't carried over, so only power users see any at first.",
                                            f"Choose the rows each person sees in {b.name}."))
            if there is None and m.api_enabled:
                item["issues"].append(issue(LOOK, f"It's published in {a.name}. It isn't in {b.name} until someone there publishes it.", "Its address and key will be different ones."))
        else:
            item["state"] = "same"
        if there is not None and (there.limit_by or []) != (m.limit_by or []):
            item["issues"].append(issue(LOOK, f"{b.name} limits its rows by {_names(there.limit_by or []) or 'nothing'}, and {a.name} by {limits or 'nothing'}. That's left as it is.",
                                        f"Change it in {b.name} if it should be the same."))
        items.append(item)

    b_groups = {g.name: g for g in b.store.list_groups()}
    for g in a.store.list_groups():
        there = b_groups.get(g.name)
        item = _item("group", g.name, there is None)
        item["needs"] = sorted(f"source:{m}" for m in g.members if not m.startswith("#") and m not in b_src)
        item["schedule"] = describe(g.schedule) if g.schedule else None
        if there is None:
            item["changes"] = [f"loads {_names(g.members)}"] + ([f"runs {_lower(item['schedule'])}"] if g.schedule else [])
            if g.schedule and not g.enabled:
                item["issues"].append(issue(LOOK, f"It's switched off in {a.name}, so it will be off in {b.name} too."))
            if g.notify:
                item["changes"].append("emails the same people")
        else:
            if set(g.members) - set(there.members):
                item["changes"].append(f"also loads {_names(set(g.members) - set(there.members))}")
            if set(there.members) - set(g.members):
                item["changes"].append(f"stops loading {_names(set(there.members) - set(g.members))}")
            if (g.schedule or None) != (there.schedule or None):
                item["changes"].append(f"runs {_lower(describe(g.schedule)) if g.schedule else 'only when started'} (it runs {_lower(describe(there.schedule)) if there.schedule else 'only when started'})")
                item["issues"].append(issue(LOOK, f"Its schedule in {b.name} is replaced.", "Leave the group out if that stage keeps times of its own."))
            if not item["changes"]:
                item["state"] = "same"
            if g.schedule and not there.enabled:
                item["issues"].append(issue(LOOK, f"It's switched off in {b.name}, and stays off."))
        items.append(item)

    for item in items:
        item["ready"] = item["state"] != "same" and not any(i["level"] == STOP for i in item["issues"])
    only = {"sources": sorted(set(b_src) - set(a_src)), "views": sorted(set(b_views) - set(a_views)),
            "models": sorted(set(b_models) - {m.name for m in a.store.list_models()}),
            "groups": sorted(set(b_groups) - {g.name for g in a.store.list_groups()})}
    # what was looked at: not only what's said about it, but the very SQL and settings behind it
    behind = [items, {n: x.config for n, x in a_src.items()}, a_views, [(m.name, m.sql, m.limit_by) for m in a.store.list_models()],
              [(g.name, g.members, g.schedule, g.enabled, g.notify) for g in a.store.list_groups()]]
    return {"items": items, "only_there": only, "seen": hashlib.sha256(json.dumps(behind, sort_keys=True, default=str).encode()).hexdigest()}


def _lower(text: str) -> str:
    return text[:1].lower() + text[1:]


# -- promoting ---------------------------------------------------------------------------------

_locks: dict[int, threading.Lock] = {}
ORDER = ("source", "view", "model", "group")


def promote(a: Side, b: Side, picked: list[str], seen: str, by: str, *, schedules: bool = True, load: bool = False) -> dict[str, Any]:
    """Put the picked items into tenant b. Each goes on its own: one that can't is reported, and the rest still go."""
    lock = _locks.setdefault(b.id, threading.Lock())
    if not lock.acquire(blocking=False):
        raise PromoteError(f"someone is promoting to {b.label} right now; try again in a moment", 409)
    try:
        now = plan(a, b)
        if now["seen"] != seen:
            raise PromoteError("something has changed since you compared them; look at it again, then promote", 409)
        items = {i["id"]: i for i in now["items"]}
        unknown = [p for p in picked if p not in items]
        if unknown or not picked:
            raise PromoteError(f"there's no {', '.join(unknown)} to promote" if unknown else "pick something to promote")
        todo = sorted((items[p] for p in dict.fromkeys(picked)), key=lambda i: ORDER.index(i["kind"]))
        done: dict[str, dict[str, Any]] = {}
        a_src, a_groups = a.sources(), {g.name: g for g in a.store.list_groups()}
        a_views = a.objects() if any(i["kind"] == "view" for i in todo) else {}
        waiting: list[dict[str, Any]] = []
        for item in todo:
            if not item["ready"]:
                why = item["issues"] if item["state"] != "same" else [issue(LOOK, "It was already the same there.")]
                done[item["id"]] = _result(item, "same" if item["state"] == "same" else "failed", why)
            elif item["kind"] == "source":
                done[item["id"]] = _try(item, lambda i=item: _put_source(a_src[i["name"]], a, b))
            elif item["kind"] == "view":
                waiting.append(item)
            elif item["kind"] == "model":
                waiting = _put_views(waiting, a_views, b, done)
                done[item["id"]] = _try(item, lambda i=item: _put_model(a.store.get_model(i["name"]), a, b))
            else:
                waiting = _put_views(waiting, a_views, b, done)
                done[item["id"]] = _try(item, lambda i=item: _put_group(a_groups[i["name"]], schedules, b))
        _put_views(waiting, a_views, b, done)
        results = [done[i["id"]] for i in todo]
        loading = []
        if load:
            for r in results:
                if r["kind"] == "source" and r["status"] == "done" and not (a_src[r["name"]].type == "file" and not b.store.get_source(r["name"]).config.get("pattern")):
                    try:
                        b.queue.add(r["name"], by=f"Promoted from {a.name}")
                        loading.append(r["name"])
                    except ValueError as exc:
                        r["issues"].append(issue(LOOK, f"Its load couldn't be started: {exc}."))
        report = {"from": a.label, "to": b.label, "results": results, "loading": loading}
        report["id"] = b.store.add_promotion(by, a.id, report)
        went = [f"{r['kind']} {r['name']}" for r in results if r["status"] == "done"]
        if went:
            b.store.add_audit(by, f"Promoted from {a.label}: {', '.join(went)}"[:2000])
        return report
    finally:
        lock.release()


def _result(item: dict[str, Any], status: str, issues: list[dict[str, str]]) -> dict[str, Any]:
    return {k: item[k] for k in ("id", "kind", "name", "new", "changes")} | {"status": status, "issues": issues}


def _try(item: dict[str, Any], go: Any) -> dict[str, Any]:
    try:
        return _result(item, "done", item["issues"] + (go() or []))
    except Stop as exc:
        return _result(item, "failed", [exc.issue])
    except Exception as exc:
        said = getattr(exc, "detail", None) or str(exc).strip("'\"") or type(exc).__name__
        if not isinstance(exc, ValueError) and not hasattr(exc, "detail"):
            log.exception("promoting %s failed", item["id"])
            said = said.splitlines()[0]
        return _result(item, "failed", [issue(STOP, str(said)[:600], "Nothing else was held up by it. Put it right, then promote it again.")])


def _put_source(src: Any, a: Side, b: Side) -> list[dict[str, str]]:
    there = b.sources().get(src.name)
    if b.loading(src.name):
        raise Stop(f"It's loading in {b.name} right now.", "Promote it once that's finished.")
    config, _ = merged(src, there, a, b)
    pairs = _pairs(src, config)
    known = set(targets.tables(there)) if there is not None else set()
    for _, ref in pairs:
        if ref not in known and b.store.table_exists(ref):
            raise Stop(f"{b.name} already has a table named {ref}.", "Rename or remove one of them.")
    b.store.save_source(src.name, src.type, config)
    b.store.forget_place_config(src.name)
    notes: list[dict[str, str]] = []
    for here, ref in pairs:
        notes += _put_table(here, ref, a, b)
    mine, theirs = a.store.tags_by_source().get(src.name, []), b.store.tags_by_source().get(src.name, [])
    b.store.set_source_tags(src.name, sorted({*mine, *theirs}))
    return notes + _check(src, config, a, b)


def _put_table(here: str, there: str, a: Side, b: Side) -> list[dict[str, str]]:
    notes = []
    kinds = _columns(a, here)
    data = b.store.data_for(there)
    fresh = not b.store.table_exists(there)
    if kinds:
        if fresh:  # empty, so the views and models that read it work before its first load
            _TableWriter(data, there, False)._create_from(kinds)
        else:
            theirs = _columns(b, there) or {}
            for c, k in kinds.items():
                if c in theirs and merge_kinds(theirs[c], k) == theirs[c]:
                    continue
                try:
                    _TableWriter(data, there, False)._evolve({c: k})
                except Exception as exc:  # a view uses it, say
                    notes.append(issue(LOOK, f"{there}: {c} couldn't be made {merge_kinds(theirs.get(c), k)}: {str(exc).splitlines()[0]}", getattr(exc, "todo", "")))
        b.store.refresh_current_view(there)
    mine, theirs_key = _key(a, here), _key(b, there)
    if mine and not theirs_key:
        try:
            if fresh or not b.store.count_rows(there):  # nothing to check it against: its first load will
                b.store.save_table_key(there, mine)
                b.store.set_history(there, True)
            else:
                keys.choose_key(b.store, there, mine)
        except ValueError as exc:
            notes.append(issue(LOOK, f"{there} didn't get the natural key {' + '.join(mine)}: {exc}.", f"Look at the repeated or empty values in {b.name}, then set the key there."))
    column = a.store.get_increment(here)
    if column and column != b.store.get_increment(there):
        try:
            keys.choose_increment(b.store, there, column) if b.store.table_exists(there) else b.store.save_increment(there, column)
        except ValueError as exc:
            notes.append(issue(LOOK, f"{there} won't load incrementally by {column}: {exc}."))
    b.store.set_hidden(there, here in a.store.hidden())
    return notes


def _check(src: Any, config: dict[str, Any], a: Side, b: Side) -> list[dict[str, str]]:
    """Whether a database source finds its tables, and the columns its loads had in tenant a, where it reads now."""
    if src.type != "dbtable":
        return []
    try:
        found = {d.key: {f.name.lower() for f in d.columns} for d in b.engine.discover(src.name)}
    except Exception as exc:
        return [issue(LOOK, f"{b.name} can't read it yet: {str(exc).splitlines()[0][:400].rstrip(".")}.", f"Check where it reads in {b.name}.")]
    notes = []
    mine = {d.key: {f.name.lower(): f.name for f in d.columns} for _, d in a.store.list_datasets(src.name)}
    for key, columns in mine.items():
        gone = [n for low, n in columns.items() if low not in found.get(key, set())] if key in found else []
        if gone:
            notes.append(issue(LOOK, f"{b.name}'s {key} has no column {_names(gone)}, which {a.name}'s has.", "They'd stay empty. Has that change been made in that stage's own database?"))
    return notes


def _put_views(items: list[dict[str, Any]], views: dict[str, Any], b: Side, done: dict[str, dict[str, Any]]) -> list[Any]:
    """Views can read each other, in any order: go round until no more go in."""
    left, tried = items, {}
    while left:
        again = []
        for item in left:
            r = tried[item["id"]] = _try(item, lambda i=item: b.author.deploy(views[i["name"]]["sql"]) and None)
            if r["status"] == "failed":
                again.append(item)
        if len(again) == len(left):
            break
        left = again
    done.update(tried)
    return []


def _put_model(m: Any, a: Side, b: Side) -> list[dict[str, str]]:
    b.check_model(m.sql, m.destination)  # it has to run there
    there = b.store.get_model(m.name)
    b.store.save_model(m.name, m.destination, m.sql, m.created_by)
    if there is None:
        if m.limit_by:
            b.store.set_model_limits(m.name, m.limit_by)
        fast = a.store.get_model_fast(m.name)
        if fast is not None:
            b.store.save_model_fast(m.name, enabled=fast.enabled, keep=fast.keep, stale=True)
    return []


def _put_group(g: Any, schedules: bool, b: Side) -> list[dict[str, str]]:
    have = b.sources()
    members = [m for m in g.members if m.startswith("#") or m in have]
    missing = [m for m in g.members if m not in members]
    if not members:
        raise Stop(f"None of the sources it loads is in {b.name}.", f"Promote {_names(missing)} too.")
    there = next((x for x in b.store.list_groups() if x.name == g.name), None)
    if there is None:
        b.groups.create(g.name, members, g.schedule, bool(g.enabled and (schedules or not g.schedule)), g.notify)
    else:
        b.groups.update(there.id, g.name, members, g.schedule, there.enabled)
    notes = [issue(LOOK, f"It doesn't load {_names(missing)}, which {b.name} doesn't have.", "Promote them, then promote the group again.")] if missing else []
    if there is None and g.enabled and g.schedule and not schedules:
        notes.append(issue(LOOK, "It was put in switched off, as you asked.", f"Switch it on in {b.name} when it's ready."))
    return notes


# -- where each stage reads ---------------------------------------------------------------------


def places(path: list[Side]) -> list[dict[str, Any]]:
    """Each source, and where it reads at every stage of the path."""
    rows: dict[str, dict[str, Any]] = {}
    for side in path:
        waiting = {p["source"]: p for p in side.store.list_places()}
        have = side.sources()
        for name in {*have, *(n for n, p in waiting.items() if p["config"] is not None)}:
            src, row = have.get(name), waiting.get(name)
            type_, config = (src.type, src.config) if src else (row["type"], row["config"])
            r = rows.setdefault(name, {"source": name, "type": type_, "stages": {}})
            r["stages"][side.id] = {"there": src is not None, "reads": place(type_, config), "own_request": bool(row and row["own"])}
    for r in rows.values():
        seen: dict[str, int] = {}
        for side in path:
            at = r["stages"].get(side.id)
            if at and r["type"] != "file" or at and "\u2192" in at["reads"]:
                at["same_as"] = next((s.name for s in path if s.id == seen.get(at["reads"])), None)
                seen.setdefault(at["reads"], side.id)
    return [rows[n] for n in sorted(rows)]


def set_place(name: str, given: dict[str, Any], a: Side, b: Side, by: str) -> dict[str, Any]:
    """Say where a source reads in tenant b: kept until it's promoted there, or changed right away if it's there already."""
    src = a.sources().get(name)
    if src is None:
        raise PromoteError(f"{a.label} has no source named {name}", 404)
    there = b.sources().get(name)
    if there is not None and there.type != src.type:
        raise PromoteError(f"{b.label} has another kind of source named {name}", 409)
    if there is not None and b.loading(name):
        raise PromoteError(f"it's loading in {b.label} right now; try again once that's finished", 409)
    row = b.store.get_place(name) or {}
    try:
        ahead: dict[str, str] = {}
        if src.type == "curl" and there is not None and given.get("secrets") and not given.get("command"):
            # keys for places its request gets only when tenant a's is promoted: kept until then
            known, coming = _secrets_by_place(there.config), _secrets_by_place(src.config)
            ahead = dict((row.get("config") or {}).get("ahead") or {})
            for said in [x for x in given["secrets"] if x not in known and x in coming]:
                value = given["secrets"][said]
                given = {**given, "secrets": {k: v for k, v in given["secrets"].items() if k != said}}
                if value:
                    ahead[said] = _typed(value, src.config["variables"][coming[said][0]], a, b)
        config, own = new_place(src, there.config if there is not None else row.get("config"), there is not None, given, a, b)
    except PromoteError:
        raise
    except ValueError as exc:
        raise PromoteError(str(exc).strip("'\"")) from None
    if not given.get("command") and not given.get("same"):
        own = bool(row.get("own"))
    if there is not None:
        whole = _attached(there, config)
    else:
        was = b.store.get_place(name)
        b.store.save_place(name, src.type, config, own, by)
        try:
            whole, _ = merged(src, None, a, b)
        except Stop as exc:
            whole = None
            if given.get("test", True):
                _put_back(b, name, was)
                raise PromoteError(f"{exc.issue['text']} {exc.issue['todo']}") from None
    if given.get("test", True) and whole is not None:
        try:
            _test(src.type, whole, b)
        except Exception as exc:
            if there is None:
                _put_back(b, name, was)
            raise PromoteError(f"it can't be read there, so nothing was changed: {str(exc).splitlines()[0][:600]}") from None
    if there is not None:
        b.store.save_source(name, src.type, whole)
        b.store.save_place(name, src.type, {"ahead": ahead} if ahead else None, own, by)
    reads = place(src.type, whole if whole is not None else config)
    b.store.add_audit(by, f"Set where {name} reads: {reads}")
    return {"source": name, "tenant": b.id, "reads": reads, "there": there is not None}


def _put_back(b: Side, name: str, was: dict[str, Any] | None) -> None:
    if was:
        b.store.save_place(name, was["type"], was["config"], was["own"], was["by"])
    else:
        b.store.remove_place(name)


def _attached(there: Any, config: dict[str, Any]) -> dict[str, Any]:
    """A source that's in the tenant already, with its content as it is and a new connection."""
    if there.type == "dbtable":
        content = {k: copy.deepcopy(v) for k, v in there.config.items() if k in DB_CONTENT}
        schema = config.get("place_schema")
        if schema:
            content["schema"] = schema
            for i in content.get("tables") or []:
                i["schema"] = schema
        return {**{k: v for k, v in config.items() if k not in (*DB_CONTENT, "place_schema")}, **content}
    if there.type == "curl":
        return {**config, **{k: there.config[k] for k in (*API_CONTENT, "target", "destination") if k in there.config}}
    where = WHERE_FILE if there.type == "file" else WHERE_SHEET
    return {**{k: v for k, v in there.config.items() if k not in where}, **{k: v for k, v in config.items() if k in where}}


def _test(type_: str, config: dict[str, Any], b: Side) -> None:
    if type_ == "dbtable":
        with b.engine._open(type_, config) as conn:
            conn.discover()
    elif type_ == "curl":
        with b.engine._open(type_, config) as conn:
            conn.fetch(curl.REQUEST_NAME)
    elif type_ == "file" and config.get("pattern") and not filesets.matching_files(config["folder"], config["pattern"], b.engine.server_files):
        raise ValueError(f"no file in {config['folder']} matches {config['pattern']}")
