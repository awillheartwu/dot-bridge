import json
import re

from . import __version__, signing, webhook
from .db import identifier
from .lan_api import TASK_PATTERN, string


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
        "summary": {**TEXT, "description": "Up to 4000 UTF-8 bytes"},
        "details": {**TEXT, "description": "Up to 131072 UTF-8 bytes"},
        "artifacts": {"type": "array", "items": schema({"kind": KIND, "value": TEXT})},
    },
    ["task_id", "status", "summary"],
)
TOOLS = {
    "get_task": (
        "Read a workstation task and acknowledge receipt. Respect user boundaries.",
        schema(TASK),
    ),
    "report_task_result": ("Save a task result or request input.", REPORT),
    "list_pending_tasks": (
        "List recent incomplete task metadata.",
        schema({"limit": {"type": "integer", "minimum": 1, "maximum": 50}}, []),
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
    ttl = p.get("ttlMs", maximum)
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
        return {"tasks": db.tasks(limit, pending=True)}
    if not re.fullmatch(TASK_PATTERN, string(args["task_id"], 37)):
        raise ValueError
    if name == "get_task":
        return db.read_task(args["task_id"])
    if args["status"] not in STATUS["enum"]:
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
    match method:
        case "initialize":
            return {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}, "events": {}},
                "serverInfo": {"name": "dot-bridge", "version": __version__},
            }
        case "notifications/initialized" | "ping":
            return {}
        case "events/list":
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


def error(code, message, rpc_id=None):
    return 200, {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": code, "message": message},
    }


def handle(db, req):
    if (
        not isinstance(req, dict)
        or req.get("jsonrpc") != "2.0"
        or not isinstance(req.get("method"), str)
        or type(req.get("id")) not in (str, int, type(None))
    ):
        return error(-32600, "Invalid request")
    if "id" not in req:
        return 202, None
    rpc_id = req["id"]
    try:
        params = req.get("params", {})
        if not isinstance(params, dict):
            raise TypeError
        result = dispatch(db, req["method"], params)
        return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": result}
    except webhook.VerificationError:
        return error(-32015, "Verification failed", rpc_id)
    except (ValueError, TypeError):
        return error(-32602, "Invalid params", rpc_id)
    except LookupError:
        return error(-32601, "Method not found", rpc_id)
