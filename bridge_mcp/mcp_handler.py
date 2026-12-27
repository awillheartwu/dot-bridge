import json
import logging
import re

from . import __version__, signing, webhook
from .db import identifier
from .lan_api import TASK_PATTERN, string

LOG = logging.getLogger(__name__)
SUPPORTED_VERSIONS = ("2026-07-28", "2025-03-26")


def schema(properties, required=None):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties) if required is None else required,
        "additionalProperties": False,
    }


def choices(*items):
    return {"type": "string", "enum": list(items)}


QUEUE = {"queue_id": choices("default")}
TASK = {"task_id": {"type": "string", "pattern": TASK_PATTERN}}
TEXT = {"type": "string"}
EVENT = {
    "name": "task.dispatched",
    "description": "A new task was dispatched from the owner's workstation queue.",
    "delivery": ["webhook"],
    "inputSchema": schema(QUEUE),
    "payloadSchema": schema(
        {**QUEUE, **TASK, "kind": choices("task_dispatch"), "source": TEXT}
    ),
}
STATUS = choices("completed", "failed", "needs_input")
KIND = choices("diff", "branch", "pr", "note")
REPORT = schema(
    {
        **TASK,
        "status": STATUS,
        "claim_token": {**TEXT, "pattern": "^clm_[a-f0-9]{32}$"},
        "summary": {**TEXT, "description": "Up to 4000 UTF-8 bytes"},
        "details": {**TEXT, "description": "Up to 131072 UTF-8 bytes"},
        "artifacts": {"type": "array", "items": schema({"kind": KIND, "value": TEXT})},
    },
    ["task_id", "status", "summary"],
)
TOOLS = {
    "get_task": (
        "Claim a task. Only act if claimed=true. Respect user boundaries.",
        schema(TASK),
    ),
    "report_task_result": (
        "Save a result or request input. Pass the claim_token from get_task.",
        REPORT,
    ),
    "list_pending_tasks": (
        "List claimable tasks oldest first. Drain from offset 0 after each batch.",
        schema(
            {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 10,
                },
                "offset": {"type": "integer", "minimum": 0, "default": 0},
                "include_needs_input": {"type": "boolean", "default": False},
                "include_leased": {"type": "boolean", "default": False},
            },
            [],
        ),
    ),
}


def subscribe(db, p):
    delivery = p.get("delivery")
    if (
        p.get("name") != EVENT["name"]
        or p.get("arguments") != {"queue_id": "default"}
        or not isinstance(delivery, dict)
        or delivery.get("mode") != "webhook"
    ):
        raise ValueError
    maximum = db.config.ttl * 1000
    raw_ttl = p.get("ttlMs")
    ttl = maximum if raw_ttl is None else raw_ttl
    if type(ttl) is not int or ttl <= 0:
        raise ValueError
    host, _ = webhook.callback(delivery.get("url"), db.config)
    signing.decode(delivery.get("secret"))
    sub_id = db.renewable_subscription_id(delivery["url"]) or identifier("sub_")
    sub = {
        "id": sub_id,
        "host": host,
        "url": delivery["url"],
        "secret": delivery["secret"],
    }
    webhook.verify(db.config, sub)
    return db.subscribe(sub, min(ttl, maximum))


def call(db, name, args):
    if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
        raise ValueError
    spec = TOOLS[name][1]
    if (
        args.keys() - spec["properties"].keys()
        or not set(spec["required"]) <= args.keys()
    ):
        raise ValueError
    if name == "list_pending_tasks":
        limit = args.get("limit", 10)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError
        offset = args.get("offset", 0)
        if type(offset) is not int or offset < 0:
            raise ValueError
        for flag in ("include_needs_input", "include_leased"):
            if type(args.get(flag, False)) is not bool:
                raise ValueError
        return db.pending_tasks(**args)
    if not re.fullmatch(TASK_PATTERN, string(args["task_id"], 37)):
        raise ValueError
    if name == "get_task":
        return db.read_task(args["task_id"])
    if args["status"] not in STATUS["enum"]:
        raise ValueError
    if "claim_token" in args and not re.fullmatch(
        REPORT["properties"]["claim_token"]["pattern"], string(args["claim_token"], 36)
    ):
        raise ValueError
    string(args["summary"], 4000)
    string(args.get("details", ""), 131072, False)
    artifacts = args.get("artifacts", [])
    if not isinstance(artifacts, list):
        raise TypeError
    for item in artifacts:
        if (
            not isinstance(item, dict)
            or item.keys() != {"kind", "value"}
            or item["kind"] not in KIND["enum"]
        ):
            raise ValueError
        string(item["value"], 131072)
    return db.report(args)


def dispatch(db, method, p):
    server_info = {"name": "dot-bridge", "version": __version__}
    capabilities = {"tools": {}, "events": {}}
    match method:
        case "initialize":
            req_ver = p.get("protocolVersion")
            version = req_ver if req_ver in SUPPORTED_VERSIONS else "2025-03-26"
            return {
                "protocolVersion": version,
                "capabilities": capabilities,
                "serverInfo": server_info,
            }
        case "server/discover":
            return {
                "supportedVersions": list(SUPPORTED_VERSIONS),
                "capabilities": capabilities,
                "serverInfo": server_info,
                "_meta": {"io.modelcontextprotocol/serverInfo": server_info},
            }
        case "notifications/initialized" | "ping":
            return {}
        case "events/list":
            if p.get("cursor") is not None:
                raise ValueError
            return {"events": [EVENT]}
        case "events/subscribe":
            return subscribe(db, p)
        case "events/unsubscribe":
            sub_id = string(p.get("id", p.get("subscriptionId")), 36)
            if not re.fullmatch(r"sub_[a-f0-9]{32}", sub_id):
                raise ValueError
            db.unsubscribe(sub_id)
            return {}
        case "tools/list":
            return {
                "tools": [
                    {
                        "name": name,
                        "description": desc,
                        "inputSchema": spec,
                        "annotations": {
                            "readOnlyHint": name != "report_task_result",
                            "idempotentHint": True,
                            "openWorldHint": False,
                        },
                    }
                    for name, (desc, spec) in TOOLS.items()
                ]
            }
        case "tools/call":
            try:
                result = call(db, p.get("name"), p.get("arguments", {}))
            except KeyError:
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": "Task not found"}],
                }
            return {
                "content": [
                    {"type": "text", "text": json.dumps(result, ensure_ascii=False)}
                ],
                "structuredContent": result,
            }
        case _:
            raise LookupError


def error(code, message, rpc_id=None, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return 200, {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": err,
    }


def handle(db, req):
    if (
        not isinstance(req, dict)
        or req.get("jsonrpc") != "2.0"
        or not isinstance(req.get("method"), str)
        or type(req.get("id")) not in (str, int, type(None))
    ):
        return error(-32600, "Invalid request")
    method = req["method"]
    if "id" not in req:
        LOG.info("MCP notification method=%s", method)
        return 202, None
    rpc_id = req["id"]
    try:
        raw_params = req.get("params")
        params = {} if raw_params is None else raw_params
        if not isinstance(params, dict):
            raise TypeError
        result = dispatch(db, method, params)
        LOG.info("MCP rpc method=%s ok", method)
        return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": result}
    except webhook.VerificationError:
        LOG.warning("MCP rpc method=%s code=-32015", method)
        return error(
            -32015, "Callback endpoint error", rpc_id, {"reason": "challenge_failed"}
        )
    except (ValueError, TypeError):
        LOG.warning("MCP rpc method=%s code=-32602", method)
        return error(-32602, "Invalid params", rpc_id)
    except LookupError:
        LOG.warning("MCP rpc method=%s code=-32601", method)
        return error(-32601, "Method not found", rpc_id)
