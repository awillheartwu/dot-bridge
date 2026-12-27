import hmac
import re
from urllib.parse import parse_qs, urlsplit

from . import __version__

TASK_ID = r"task-[a-f0-9]{32}"
TASK_PATTERN = rf"^{TASK_ID}$"
ACTION = re.compile(rf"/api/tasks/({TASK_ID})/(reply|cancel)")
SOURCES = ("manual", "t3", "codex", "antigravity", "claude", "other")


def authorized(headers, config):
    values = headers.get_all("Authorization", [])
    return len(values) == 1 and hmac.compare_digest(
        values[0].encode(), ("Bearer " + config.token).encode()
    )


def string(value, maximum, required=True):
    if (
        not isinstance(value, str)
        or (required and not value.strip())
        or len(value.encode()) > maximum
    ):
        raise ValueError
    return value


def create(db, body):
    if not isinstance(body, dict) or body.keys() - {
        "source",
        "idempotency_key",
        "title",
        "instructions",
        "context",
        "reply_hint",
    }:
        raise ValueError
    if body.get("source") not in SOURCES or not isinstance(
        body.get("context", {}), dict
    ):
        raise ValueError
    string(body.get("idempotency_key"), 256)
    string(body.get("title"), 1024)
    string(body.get("instructions"), db.config.max_instructions)
    string(body.get("reply_hint", ""), 4096, False)
    return db.create({"context": {}, "reply_hint": "", **body})


def handle(db, method, path, read):
    parts = urlsplit(path)
    route, query = parts.path, parts.query
    if method == "POST" and route == "/api/tasks":
        return create(db, read())
    if method == "POST" and (match := ACTION.fullmatch(route)):
        task_id, action = match.groups()
        body = read()
        if not isinstance(body, dict):
            raise ValueError
        body = body.copy()
        if action == "reply":
            if body.keys() - {"idempotency_key", "reply", "source"}:
                raise ValueError
            string(body.get("idempotency_key"), 256)
            string(body.get("reply"), 16384)
            if body.setdefault("source", "t3") not in SOURCES:
                raise ValueError
        else:
            if body.keys() - {"idempotency_key", "reason"}:
                raise ValueError
            for field, size in (("idempotency_key", 256), ("reason", 1024)):
                value = string(body.get(field, ""), size, False)
                body[field] = value if value.strip() else None
        return db.resolve_input(task_id, action, body)
    if method == "GET":
        if route == "/api/status":
            return 200, dict(version=__version__, **db.stats())
        if route == "/api/tasks":
            params = parse_qs(query, max_num_fields=8)
            limit = int(params.get("limit", ["20"])[0])
            offset = int(params.get("offset", ["0"])[0])
            if not (1 <= limit <= 100 and 0 <= offset <= 2**31 - 1):
                raise ValueError
            return 200, {
                "tasks": db.tasks(limit, offset, params.get("status", [None])[0])
            }
        task_id = route.removeprefix("/api/tasks/")
        if route.startswith("/api/tasks/") and re.fullmatch(TASK_PATTERN, task_id):
            return 200, db.detail(task_id)
    return 404, {"error": "not found"}
