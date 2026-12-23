"""Which data each person sees: everything, everything but some tags, some tags, or nothing.

Set per user on the admin page (or `eyetable users add --see`) and kept in users.access as
{"all": bool, "tags": [...], "except": [...]}. Super admins and power users always see everything.

  * `all` covers every table, also untagged ones and ones added later.
  * `all` but some tags: a table with any of those tags is hidden whatever else it's tagged, and
    so is one with no tags at all, since someone may have forgotten to tag it.
  * Some tags: a table with any of them is seen. Untagged ones aren't.

A table's tags are those of the source that loads it. A table no source loads counts as untagged.

Someone who sees everything is not affected by anything here. For anyone else ("limited"):

  * LIMITED_ROUTES lists the API calls they can make and what each is checked against. A call
    that isn't listed is refused, so a new one is closed to them until someone thinks about it.
  * Their queries run as a database role that can read only what they may see (query.py), so a
    hidden table can't be reached by typing its name.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from eyetable import targets
from eyetable.identifiers import normalize_tag
from eyetable.store import CoreStore

ALL = "all"  # reserved: no source can be tagged #all
SEES_ALL_ROLES = ("admin", "power")


class AccessError(ValueError):
    pass


@dataclass(frozen=True)
class Access:
    all: bool = False
    tags: frozenset[str] = field(default_factory=frozenset)
    minus: frozenset[str] = field(default_factory=frozenset)

    @property
    def limited(self) -> bool:
        return not self.all or bool(self.minus)

    @property
    def nothing(self) -> bool:
        return not self.all and not self.tags

    def sees(self, tags: Any) -> bool:
        """Whether something with these tags is seen."""
        tags = set(tags)
        if self.minus & tags:
            return False
        if self.all:
            return bool(tags) or not self.minus
        return bool(self.tags & tags)

    def as_dict(self) -> dict[str, Any]:
        return {"all": self.all, "tags": sorted(self.tags), "except": sorted(self.minus)}

    def describe(self) -> str:
        names = lambda tags: ", ".join(f"#{t}" for t in sorted(tags))  # noqa: E731
        if self.all:
            return f"everything except {names(self.minus)}" if self.minus else "everything"
        return names(self.tags) or "nothing yet"


EVERYTHING = Access(all=True)
NOTHING = Access()


def load(stored: Any) -> Access:
    """What's in users.access. Anything missing or unclear sees nothing."""
    if not isinstance(stored, dict):
        return NOTHING
    if stored.get("all") is True:
        return Access(all=True, minus=frozenset(stored.get("except") or ()))
    return Access(tags=frozenset(stored.get("tags") or ()))


def clean(given: dict[str, Any], known: set[str]) -> Access:
    """Access as picked on the admin page. `known`: the tags there are; a misspelled one is refused,
    since "all but #finnace" would show finance."""
    try:
        tags = {normalize_tag(t) for t in given.get("tags") or []}
        minus = {normalize_tag(t) for t in given.get("except") or []}
    except ValueError as exc:
        raise AccessError(str(exc)) from None
    if ALL in tags or ALL in minus:
        raise AccessError("#all means everything; it can't be one of the tags")
    if tags and (given.get("all") or minus):
        raise AccessError("choose either everything (with or without some tags) or a list of tags")
    if minus and not given.get("all"):
        raise AccessError("leaving tags out only goes with #all")
    unknown = sorted((tags | minus) - known)
    if unknown:
        raise AccessError(f"no source has the tag {', '.join('#' + t for t in unknown)}")
    return Access(bool(given.get("all")), frozenset(tags), frozenset(minus))


def parse(text: str) -> dict[str, Any]:
    """"all", "all,-finance", "sales,toys" or "nothing" (the command line) -> what clean() takes."""
    words = [w.strip().lstrip("#") for w in text.replace(" ", ",").split(",") if w.strip()]
    if words in (["nothing"], ["none"]):
        return {}
    return {"all": ALL in words, "except": [w[1:] for w in words if w.startswith("-")],
            "tags": [w for w in words if w != ALL and not w.startswith("-")]}


def table_tags(store: CoreStore) -> dict[tuple[str, str], set[str]]:
    """(destination, table) -> the tags of the sources that load it."""
    by_source = store.tags_by_source()
    out: dict[tuple[str, str], set[str]] = {}
    for src in store.list_sources():
        for ref in _tables(store, src):
            out.setdefault((_destination(src), ref), set()).update(by_source.get(src.name, []))
    return out


def _destination(src: Any) -> str:
    return (src.config or {}).get("destination") or "eyetable"


def _tables(store: CoreStore, src: Any) -> list[str]:
    from eyetable.engine import SINGLE_TABLE_TYPES
    from eyetable.identifiers import table_name

    if src.type == "dbtable" or src.type in SINGLE_TABLE_TYPES:
        return targets.tables(src)
    return [table_name(src.name, d.name) for _, d in store.list_datasets(src.name)]


class Scope:
    """What one limited person sees, worked out afresh for each request."""

    def __init__(self, store: CoreStore, access: Access):
        self.store = store
        self.access = access
        tagged = table_tags(store)
        self._seen = {key: access.sees(tags) for key, tags in tagged.items()}
        by_source = store.tags_by_source()
        self.sources = {
            src.name for src in store.list_sources()
            if access.sees(by_source.get(src.name, []))
            and all(self._seen[(_destination(src), t)] for t in _tables(store, src))}

    def source(self, name: str) -> bool:
        return name in self.sources

    def table(self, ref: str, destination: str | None = None) -> bool:
        """Whether a loaded table is seen (without a destination: in every one that has it)."""
        found = [seen for (dest, table), seen in self._seen.items() if table == ref and destination in (None, dest)]
        return bool(found) and all(found)

    def tables(self) -> set[str]:
        """The tables seen in eyetable's own database."""
        return {t for (dest, t), seen in self._seen.items() if seen and dest == "eyetable"}


# (method, route) -> what the call is about, for someone limited. "open" calls either carry no data
# or leave out themselves what the person doesn't see. Whatever isn't here is refused.
LIMITED_ROUTES: dict[tuple[str, str], str] = {
    **{("GET", p): "open" for p in (
        "/api/session", "/api/sources", "/api/tags", "/api/schema", "/api/destinations", "/api/models", "/api/objects",
        "/api/jumps", "/api/groups", "/api/queue", "/api/runs", "/api/google", "/api/lineage", "/api/data-keys",
        "/api/odata", "/api/odata/{rest:path}")},
    **{("POST", p): "open" for p in (
        "/api/query", "/api/models", "/api/objects/kind", "/api/groups", "/api/notify/test", "/api/queue",
        "/api/schedule/preview", "/api/mcp", "/api/data-keys")},
    ("DELETE", "/api/data-keys/{key_id}"): "open",
    ("DELETE", "/api/queue"): "open",
    **{("GET", "/api/sources/{name}" + p): "source" for p in ("", "/settings", "/preview", "/file-location")},
    **{("POST", "/api/sources/{name}" + p): "source" for p in ("/reload", "/sample", "/run", "/statements/preview", "/uploads")},
    ("PUT", "/api/sources/{name}/statements"): "source",
    ("DELETE", "/api/sources/{name}/statements"): "source",
    ("GET", "/api/tables/{table}/keys"): "table",
    ("GET", "/api/tables/{table}/split"): "table",
    ("POST", "/api/tables/{table}/keys/scan"): "table",
    ("POST", "/api/tables/{table}/expected"): "table",
    **{("PUT", "/api/tables/{table}/" + p): "table" for p in ("key", "hidden", "split", "incremental", "history")},
    ("DELETE", "/api/tables/{table}/incremental"): "table",
    ("POST", "/api/tags/{tag}/run"): "tag",
    ("PUT", "/api/groups/{group_id}"): "group",
    ("DELETE", "/api/groups/{group_id}"): "group",
    ("POST", "/api/groups/{group_id}/run"): "group",
    ("GET", "/api/groups/{group_id}/runs"): "group",
    ("GET", "/api/group-runs/{run_id}"): "group-run",
    ("GET", "/api/jobs/{job_id}"): "job",
    ("GET", "/api/queue/{item_id}/log"): "queue",
    ("POST", "/api/queue/{item_id}/retry"): "queue",
    ("POST", "/api/queue/{item_id}/cancel"): "queue",
    ("DELETE", "/api/queue/{item_id}"): "queue",
    ("GET", "/api/models/{name}"): "model",
    ("GET", "/api/models/{name}/rows"): "model",
    ("POST", "/api/models/{name}/query"): "model",
    ("DELETE", "/api/models/{name}"): "model",
    ("GET", "/api/objects/{name}"): "object",
}
