"""An MCP server: an AI assistant (Claude, or anything else that speaks MCP) can ask questions of the models and
tables the person may see. It's three tools over the same questions the page asks, so each table's row is counted
once and people's row limits hold; there's no way to send SQL. Over HTTP, one JSON answer to each request."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from eyetable import modeling

VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
MOST = 1000

INSTRUCTIONS = (
    "Business data kept by eyetable. Start with list_data to see what there is, then describe_data for the columns of the ones that "
    "fit the question, then query_data. Prefer a model over a table when both fit: a model joins related tables and counts each "
    "table's row once, so its totals are right however it's grouped. Column names say which table they come from "
    "(invoices_total is the total of the invoices table). To see which values a column has, call query_data grouped by it with no "
    "totals. Some people see only some rows; if a result says so, mention it. Say which data and filters an answer rests on.")

_NAMES = {"type": "array", "items": {"type": "string"}}
TOOLS = [
    {"name": "list_data", "title": "List the data",
     "description": "The models and tables you can ask about, each with its column names.",
     "inputSchema": {"type": "object", "properties": {"contains": {
         "type": "string", "description": "Only those with this in their name or a column's name."}}},
     "annotations": {"readOnlyHint": True}},
    {"name": "describe_data", "title": "Describe a model or table",
     "description": "Every column of one model or table: its name, its type, and whether it's a number, date, text or yes/no.",
     "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
     "annotations": {"readOnlyHint": True}},
    {"name": "query_data", "title": "Ask a model or table",
     "description": "Totals from one model or table, grouped and filtered. With no totals, the different values of the group_by columns.",
     "inputSchema": {"type": "object", "required": ["name"], "properties": {
         "name": {"type": "string", "description": "A model or table from list_data."},
         "group_by": {**_NAMES, "description": "Columns to group by."},
         "totals": {"type": "array", "description": "What to work out for each group.", "items": {
             "type": "object", "required": ["column", "how"], "properties": {
                 "column": {"type": "string"}, "how": {"type": "string", "enum": list(modeling.AGGREGATES)}}}},
         "filters": {"type": "array", "description": "Only rows that meet all of these.", "items": {
             "type": "object", "required": ["column", "is"], "properties": {
                 "column": {"type": "string"}, "is": {"type": "string", "enum": list(modeling.OPERATORS)},
                 "value": {"description": "The value; a list for in; a pattern with % for like; left out for is null."}}}},
         "order_by": {"type": "array", "description": "Result columns to sort by: a group_by column, or a total as how_column, such as "
                                                      "sum_invoices_total.",
                      "items": {"type": "object", "required": ["column"], "properties": {
                          "column": {"type": "string"}, "descending": {"type": "boolean"}}}},
         "limit": {"type": "integer", "minimum": 1, "maximum": MOST, "description": "Most rows to return (100 unless given)."}}},
     "annotations": {"readOnlyHint": True}},
]


class McpError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _list(args: dict[str, Any], name: str, of: type) -> list[Any]:
    given = args.get(name) or []
    if not isinstance(given, list) or not all(isinstance(x, of) for x in given):
        raise ValueError(f"{name} is a list of {'names' if of is str else 'objects'}")
    return given


def _call(name: str, args: dict[str, Any], data: Any) -> Any:
    if name == "list_data":
        part = str(args.get("contains") or "").lower()
        found = [{"name": t["name"], "kind": t["kind"], "columns": [c["name"] for c in t["columns"]]} for t in data.things()]
        return {"data": [t for t in found if part in " ".join([t["name"], *t["columns"]]).lower()]}
    if name not in ("describe_data", "query_data"):
        raise McpError(-32602, f"there's no tool {name}")
    thing = data.thing(str(args.get("name") or ""))
    if name == "describe_data":
        return {"name": thing["name"], "kind": thing["kind"], "columns": [{k: c[k] for k in ("name", "type", "kind")} for c in thing["columns"]],
                "you_see": thing["sees"]}
    limit = args.get("limit", 100)
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ValueError("limit is a whole number")
    got = data.ask(thing, _list(args, "group_by", str), [{"field": str(t.get("column")), "agg": str(t.get("how"))} for t in _list(args, "totals", dict)],
                   [{"field": str(f.get("column")), "op": str(f.get("is") or "="), "value": f.get("value")} for f in _list(args, "filters", dict)],
                   [{"field": str(o.get("column")), "dir": "desc" if o.get("descending") else "asc"} for o in _list(args, "order_by", dict)],
                   max(1, min(limit, MOST)))
    return {**got, "you_see": thing["sees"]}


def answer(message: Any, data: Any, version: str, problem: Callable[[Exception], str | None]) -> dict[str, Any] | None:
    """The answer to one JSON-RPC message; None for a notification. `problem(exc)`: what to say about an error of the
    question's own, or None for one that isn't."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "that isn't a JSON-RPC 2.0 request"}}
    if "id" not in message:
        return None
    method, params, out = message["method"], message.get("params") or {}, {"jsonrpc": "2.0", "id": message["id"]}
    try:
        if not isinstance(params, dict):
            raise McpError(-32602, "params is an object")
        if method == "initialize":
            asked = params.get("protocolVersion")
            result: Any = {"protocolVersion": asked if asked in VERSIONS else VERSIONS[0], "capabilities": {"tools": {}},
                           "serverInfo": {"name": "eyetable", "version": version}, "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            args = params.get("arguments") or {}
            if not isinstance(args, dict):
                raise McpError(-32602, "arguments is an object")
            try:
                text, wrong = json.dumps(_call(str(params.get("name")), args, data), default=str), False
            except McpError:
                raise
            except Exception as exc:  # the assistant reads it and asks again
                said = str(exc) if isinstance(exc, ValueError) and type(exc) is ValueError else problem(exc)
                if said is None:
                    raise
                text, wrong = said, True
            result = {"content": [{"type": "text", "text": text}], "isError": wrong}
        else:
            raise McpError(-32601, f"{method} isn't something this server does")
    except McpError as exc:
        return {**out, "error": {"code": exc.code, "message": str(exc)}}
    return {**out, "result": result}
