"""The change log: who changed what, and when (eyetable.audit_log).

Every API call that changes something is either in CHANGES, with the sentence it's logged as, or in QUIET;
a test makes sure of it (tests/test_audit.py). Only what's named here is logged: a connection string, a curl
command, a password or a token never is, because no sentence takes one from the request.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

LONGEST = 20_000  # of the SQL kept with a change to a view or model


def _names(values: Any) -> str:
    return ", ".join(str(v) for v in values or []) or "none"


def _tags(values: Any) -> str:
    return ", ".join(f"#{str(v).strip().lstrip('#').lower()}" for v in values or []) or "none"


def _access(a: Any) -> str:
    if not isinstance(a, dict):
        return ""
    if a.get("all"):
        return "sees everything" + (f" except {_tags(a.get('except'))}" if a.get("except") else "")
    return f"sees {_tags(a['tags'])}" if a.get("tags") else "sees nothing yet"


def _load(b: dict) -> str:
    return ("an incremental" if b.get("incremental") else "a full") + " load"


def _group(b: dict) -> str:
    from eyetable.schedule import describe

    try:
        when = describe(b["schedule"]) if b.get("schedule") else "no schedule"
    except Exception:
        when = "a schedule"
    return f"loads {_names(b.get('members'))}; {when}{'' if b.get('enabled', True) else ', turned off'}; emails {b.get('notify') or 'no one'}"


def _user(p: dict, b: dict) -> str:
    return f"Set {p['email']}'s role to {_role(b.get('role'))}" + (f" ({_access(b['access'])})" if b.get("access") else "")


def _role(role: Any) -> str:
    from eyetable.users import ROLE_NAMES

    return ROLE_NAMES.get(str(role), str(role))


def _settings(b: dict) -> str:
    said = {"connection": "its connection", "password": "its password", "schema": "the schema it reads", "table": "the table it reads",
            "command": "its curl command", "secrets": "its secrets", "certificate": "its certificate", "remove_certificate": "removed its certificate",
            "use": "which saved secret it uses", "folder": "its folder", "pattern": "its file pattern", "name": "its name"}
    return _names(said[k] for k in said if b.get(k))


def _tenant(p: dict, b: dict) -> str:
    did = ([f"gave it to {b['customer']}"] if b.get("customer") else []) + ([f"renamed it {b['name']}"] if b.get("name") else []) + (
        ["paused it" if b["paused"] else "resumed it"] if b.get("paused") is not None else []) + (
        [f"let its sources reach {_names(b['allow'])}"] if b.get("allow") is not None else []) + (
        [f"let its file sources read {_names(b['folders'])}"] if b.get("folders") is not None else [])
    return f"Changed tenant {p['tenant_id']}: {_names(did)}"


def _billing(p: dict, b: dict) -> str:
    said = {"base": "a month ${}", "included": "sources included {}", "extra": "each source more ${}", "notice_days": "days of notice {}"}
    return f"Changed what customer {p['customer_id']} is billed: {_names(said[k].format(b[k]) for k in said if b.get(k) is not None)}"


def rows_said(rules: Any) -> str:
    """Row limits in words: Unit North, South and Type DME; or ..."""
    if not rules:
        return "none"
    return "; or ".join(" and ".join(f"{f} {'any' if v is None else ', '.join('(blank)' if x is None else str(x) for x in v) or 'none'}"
                                     for f, v in r.items()) for r in rules)


def _deployed(sql: Any) -> str:
    from eyetable.authoring import definition_target

    target = definition_target(str(sql or ""))
    return target[2] if target else "a statement"


# (method, route) -> what to say, from the address (p) and the body (b)
CHANGES: dict[tuple[str, str], Callable[[dict, dict], str]] = {
    ("PUT", "/api/admin/users/{email}"): _user,
    ("POST", "/api/admin/users/{email}/reset-password"): lambda p, b: f"Gave {p['email']} a new temporary password",
    ("PUT", "/api/admin/users/{email}/disabled"): lambda p, b: f"{'Disabled' if b.get('disabled') else 'Enabled'} {p['email']}",
    ("DELETE", "/api/admin/users/{email}"): lambda p, b: f"Removed the user {p['email']}",
    ("PUT", "/api/admin/users/{email}/tenants"): lambda p, b: f"Gave {p['email']} these tenants: "
        + _names(f"{t.get('tenant_id')} ({_role(t.get('role'))})" for t in b.get("tenants") or []),
    ("POST", "/api/admin/tenants"): lambda p, b: f"Added the tenant {b.get('name')}" + (f" of {b['customer']}" if b.get("customer") else ""),
    ("POST", "/api/admin/tenants/{tenant_id}/create"): lambda p, b: f"Made the eyetable of tenant {p['tenant_id']}",
    ("PUT", "/api/admin/tenants/{tenant_id}"): _tenant,
    ("PUT", "/api/admin/customers/{customer_id}/billing"): _billing,
    ("POST", "/api/billing/cancel"): lambda p, b: "Cancelled the account",
    ("POST", "/api/billing/keep"): lambda p, b: "Took back the cancellation of the account",
    ("PUT", "/api/admin/customers/{customer_id}/path"): lambda p, b: f"Set the promotion path of customer {p['customer_id']} to tenants "
        + (" \u2192 ".join(map(str, b.get("tenants") or [])) or "none"),
    ("POST", "/api/promotion"): lambda p, b: f"Promoted to the next tenant: {_names(b.get('items'))}",
    ("PUT", "/api/promotion/places/{name}"): lambda p, b: f"Set where {p['name']} reads in tenant {b.get('tenant_id')}",
    ("DELETE", "/api/admin/tenants/{tenant_id}"): lambda p, b: f"Removed tenant {p['tenant_id']}",
    ("POST", "/api/admin/tokens"): lambda p, b: f"Made the API token {b.get('name')} ({_role(b.get('role', 'power'))})",
    ("DELETE", "/api/admin/tokens/{token_id}"): lambda p, b: f"Removed API token {p['token_id']}",
    ("POST", "/api/admin/customers"): lambda p, b: f"Added the customer {b.get('name')}",
    ("PUT", "/api/admin/customers/{customer_id}"): lambda p, b: f"Renamed customer {p['customer_id']} to {b.get('name')}",
    ("DELETE", "/api/admin/customers/{customer_id}"): lambda p, b: f"Removed customer {p['customer_id']}",
    ("PUT", "/api/sources/{name}/tags"): lambda p, b: f"Set the tags of {p['name']} to {_tags(b.get('tags'))}",
    ("PUT", "/api/sources/{name}/settings"): lambda p, b: f"Changed {p['name']}: {_settings(b)}",
    ("PUT", "/api/sources/{name}/tables"): lambda p, b: f"Chose the tables {p['name']} loads: "
        + _names(f"{t.get('schema')}.{t.get('name')}" for t in b.get("tables") or []),
    ("PUT", "/api/sources/{name}/statements"): lambda p, b: f"Changed the set of statements of {p['name']}",
    ("DELETE", "/api/sources/{name}/statements"): lambda p, b: f"Removed the set of statements of {p['name']}",
    ("PUT", "/api/sources/{name}/jump"): lambda p, b: f"Set {p['name']} to connect " + (f"through {b['jump']}" if b.get("jump") else "directly"),
    ("PUT", "/api/sources/{name}/destination"): lambda p, b: f"Set {p['name']} to load into {b.get('destination')}",
    ("PUT", "/api/sources/{name}/naming"): lambda p, b: f"Renamed {b.get('table') or p['name']} to {b.get('new_table') or b.get('name')}",
    ("POST", "/api/sources/{name}/reload"): lambda p, b: f"Ran {_load(b)} of {p['name']}",
    ("POST", "/api/sources/{name}/run"): lambda p, b: f"Started {_load(b)} of {p['name']}",
    ("POST", "/api/sources/{name}/sample"): lambda p, b: f"Loaded a sample of {b.get('table') or p['name']}",
    ("POST", "/api/sources/{name}/uploads"): lambda p, b: f"Loaded a file into {p['name']}",
    ("POST", "/api/gsheets"): lambda p, b: f"Loaded a sheet or workbook ({b.get('mode') or 'replace'})",
    ("POST", "/api/curl"): lambda p, b: "Added an API source from a curl command",
    ("POST", "/api/db/load"): lambda p, b: "Added database sources: " + _names(
        i.get("source") for i in b.get("items") or [] if isinstance(i, dict)),
    ("POST", "/api/queue"): lambda p, b: f"Started {_load(b)} of {b.get('table') or b.get('source')}",
    ("POST", "/api/queue/{item_id}/retry"): lambda p, b: "Retried a failed load",
    ("POST", "/api/queue/{item_id}/cancel"): lambda p, b: "Cancelled a load",
    ("POST", "/api/tags/{tag}/run"): lambda p, b: f"Started {_load(b)} of everything tagged #{p['tag'].lstrip('#')}",
    ("POST", "/api/groups"): lambda p, b: f"Made the group {b.get('name')}: {_group(b)}",
    ("PUT", "/api/groups/{group_id}"): lambda p, b: f"Changed the group {b.get('name')}: {_group(b)}",
    ("DELETE", "/api/groups/{group_id}"): lambda p, b: f"Removed group {p['group_id']}",
    ("POST", "/api/groups/{group_id}/run"): lambda p, b: f"Ran group {p['group_id']}",
    ("PUT", "/api/tables/{table}/key"): lambda p, b: f"Set the natural key of {p['table']} to {_names(b.get('columns'))}",
    ("DELETE", "/api/tables/{table}/key"): lambda p, b: f"Cleared the natural key of {p['table']}, which ends its history",
    ("PUT", "/api/tables/{table}/incremental"): lambda p, b: f"Set the incremental column of {p['table']} to {b.get('column')}",
    ("DELETE", "/api/tables/{table}/incremental"): lambda p, b: f"Cleared the incremental column of {p['table']}",
    ("PUT", "/api/tables/{table}/history"): lambda p, b: f"Turned history {'on' if b.get('on') else 'off'} for {p['table']}",
    ("PUT", "/api/tables/{table}/hidden"): lambda p, b: f"{'Hid' if b.get('hidden') else 'Brought back'} {p['table']}",
    ("PUT", "/api/tables/{table}/split"): lambda p, b: f"Set {p['table']} to load " + (f"in parts by {b['column']}" if b.get("column") else "in one query"),
    ("POST", "/api/tables/{table}/expected"): lambda p, b: f"Marked the changes in {p['table']} as seen",
    ("POST", "/api/destinations"): lambda p, b: f"Added the destination {b.get('name')}",
    ("PUT", "/api/destinations/{dest_id}"): lambda p, b: f"Changed the destination {p['dest_id']}"
        + (f", now {b['name']}" if b.get("name") and b["name"] != p["dest_id"] else "") + (" and its connection" if b.get("connection") else ""),
    ("DELETE", "/api/destinations/{dest_id}"): lambda p, b: f"Removed the destination {p['dest_id']}",
    ("POST", "/api/jumps"): lambda p, b: f"Added the jump box {b.get('name')} ({b.get('host')})",
    ("PUT", "/api/jumps/{name}"): lambda p, b: f"Changed the jump box {p['name']} ({b.get('host')})",
    ("POST", "/api/jumps/{name}/trust"): lambda p, b: f"Trusted the host key of the jump box {p['name']}",
    ("POST", "/api/jumps/{name}/new-key"): lambda p, b: f"Made a new key for the jump box {p['name']}",
    ("DELETE", "/api/jumps/{name}"): lambda p, b: f"Removed the jump box {p['name']}",
    ("POST", "/api/models"): lambda p, b: f"Saved the model {str(b.get('name')).lower()}",
    ("DELETE", "/api/models/{name}"): lambda p, b: f"Removed the model {p['name']}",
    ("POST", "/api/models/{name}/api"): lambda p, b: (
        f"Turned off the API of the model {p['name']}" if not b.get("enabled") else
        f"Published the model {p['name']} as an API" + (" with a new key" if b.get("new_key") else "")),
    ("POST", "/api/models/{name}/fast"): lambda p, b: f"Fast totals of the model {p['name']}: " + (
        "turned off" if b.get("enabled") is False else f"kept by {_names(b['keep'])}" if b.get("keep") is not None else "refreshed"),
    ("PUT", "/api/models/{name}/limits"): lambda p, b: f"Set the row limits of the model {p['name']} to go by {_names(b.get('fields'))}",
    ("PUT", "/api/models/{name}/limits/{email}"): lambda p, b: f"Set the rows {p['email']} sees of the model {p['name']} to {rows_said(b.get('rules'))}",
    ("POST", "/api/objects"): lambda p, b: f"Saved the view or procedure {b.get('name')}",
    ("POST", "/api/objects/deploy"): lambda p, b: f"Deployed {_deployed(b.get('sql'))}",
    ("POST", "/api/objects/{name}/call"): lambda p, b: f"Ran the procedure {p['name']}",
    ("DELETE", "/api/objects/{name}"): lambda p, b: f"Removed the view or procedure {p['name']}",
    ("POST", "/api/saved-secrets"): lambda p, b: f"Saved the secret {b.get('name')}"
        + (f", kept in {b['origin'].get('name')} until now" if isinstance(b.get("origin"), dict) else ""),
    ("PUT", "/api/saved-secrets/{name}"): lambda p, b: f"{'Replaced' if b.get('value') else 'Changed the note or expiry date of'} the saved secret {p['name']}",
    ("DELETE", "/api/saved-secrets/{name}"): lambda p, b: f"Removed the saved secret {p['name']}",
    ("POST", "/api/data-keys"): lambda p, b: f"Made the data key {b.get('name')}, which reads what they see",
    ("DELETE", "/api/data-keys/{key_id}"): lambda p, b: f"Removed their data key {p['key_id']}",
    ("POST", "/api/google/connect"): lambda p, b: "Saved a Google sign-in for scheduled loads",
    ("DELETE", "/api/google"): lambda p, b: "Removed the saved Google sign-in",
    ("POST", "/api/entra/sign-in"): lambda p, b: "Began a Microsoft sign-in for a database",
}
KEEPS_SQL = {("POST", "/api/models"), ("POST", "/api/objects"), ("POST", "/api/objects/deploy")}

# These look, test or tidy the page, and change nothing anyone would ask about. Signing in is logged by itself;
# a webhook's calls are runs already.
QUIET = {
    ("POST", "/api/query"), ("POST", "/api/models/{name}/query"), ("POST", "/api/objects/kind"), ("POST", "/api/schedule/preview"),
    ("POST", "/api/sources/{name}/statements/preview"), ("POST", "/api/gsheets/inspect"), ("POST", "/api/curl/inspect"),
    ("POST", "/api/db/inspect"), ("POST", "/api/files/match"), ("POST", "/api/notify/test"), ("POST", "/api/destinations/test"),
    ("POST", "/api/jumps/{name}/test"), ("POST", "/api/tables/{table}/keys/scan"), ("DELETE", "/api/queue"),
    ("DELETE", "/api/queue/{item_id}"), ("POST", "/api/session"), ("POST", "/api/password/forgot"), ("POST", "/api/password/reset"),
    ("POST", "/api/hook"), ("POST", "/api/mcp")}


def before(store: Any, directory: Any, method: str, route: str, p: dict) -> str | None:
    """What it was, for the changes where that's the question people ask."""
    try:
        if route == "/api/sources/{name}/tags":
            return _tags(store.tags_by_source().get(p["name"]))
        if route == "/api/tables/{table}/key":
            return _names((store.get_table_key(p["table"]) or {}).get("key"))
        if route == "/api/tables/{table}/incremental":
            return store.get_increment(p["table"]) or "none"
        if route == "/api/groups/{group_id}" or route == "/api/groups/{group_id}/run":
            g = store.get_group(int(p["group_id"]))
            shown = {"members": g.members, "schedule": g.schedule, "enabled": g.enabled, "notify": g.notify}
            return f"{g.name}" + ("" if route.endswith("/run") else f": {_group(shown)}")
        if route == "/api/admin/users/{email}" or route == "/api/admin/users/{email}/disabled":
            u = directory.user(p["email"])
            if u is None:
                return "not a user"
            return _role(u["role"]) + (f", {_access(u['access'])}" if isinstance(u.get("access"), dict) else "")
        if route == "/api/models/{name}/limits":
            return _names(store.get_model(p["name"].strip().lower()).limit_by)
        if route == "/api/models/{name}/limits/{email}":
            return rows_said(store.model_rules(p["name"].strip().lower()).get(p["email"].strip().lower()))
        if route in ("/api/models/{name}",) and method == "DELETE":
            row = store.get_model(p["name"].strip().lower())
            return row.sql[:LONGEST] if row else None
    except Exception:
        log.debug("nothing to say about before", exc_info=True)
    return None


def entry(method: str, route: str, p: dict, b: Any) -> dict[str, Any] | None:
    """{action, sql} for a change, or None for a call that isn't one."""
    say = CHANGES.get((method, route))
    if say is None:
        return None
    b = b if isinstance(b, dict) else {}
    return {"action": say(p, b)[:2000],
            "sql": str(b.get("sql") or "")[:LONGEST] or None if (method, route) in KEEPS_SQL else None}


def write(entries: list[dict[str, Any]]) -> str:
    """The log as text, to read or copy: newest first."""
    out = []
    for e in entries:
        out.append(f"{e['at']:%Y-%m-%d %H:%M:%S} UTC  {e['who']}  {e['action']}")
        if e["was"]:
            out.append("    was: " + e["was"].replace("\n", "\n    "))
        if e["sql"]:
            out.append("    SQL: " + e["sql"].strip().replace("\n", "\n    "))
    return "\n".join(out) + ("\n" if out else "")
