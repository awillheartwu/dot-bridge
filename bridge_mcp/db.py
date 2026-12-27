import hmac
import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
 task_id TEXT PRIMARY KEY, source TEXT NOT NULL, idempotency_key TEXT NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
 created_at TEXT NOT NULL, read_at TEXT, completed_at TEXT, lease_until TEXT, claim_token TEXT,
 needs_input_at TEXT, parent_task_id TEXT, superseded_by_task_id TEXT, cancel_reason TEXT,
 action_payload TEXT, followup_depth INTEGER NOT NULL DEFAULT 0,
 UNIQUE(source,idempotency_key)
);
CREATE TABLE IF NOT EXISTS task_results(
 task_id TEXT PRIMARY KEY REFERENCES tasks ON DELETE CASCADE, result TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS subscriptions(
 id TEXT PRIMARY KEY, queue_id TEXT UNIQUE NOT NULL, host TEXT NOT NULL,
 url TEXT NOT NULL, secret TEXT NOT NULL, previous_secret TEXT, previous_expires_at TEXT,
 expires_at TEXT NOT NULL, verified_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS outbox(
 event_id TEXT PRIMARY KEY, task_id TEXT UNIQUE NOT NULL REFERENCES tasks ON DELETE CASCADE,
 subscription_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 next_at TEXT, http_status INTEGER
);
CREATE INDEX IF NOT EXISTS due ON outbox(status,next_at);
"""

FIELDS = """t.task_id,source,title,t.status,created_at,read_at,completed_at,lease_until,
 coalesce(o.status,'no_subscription') AS delivery_status"""
FROM_TASKS = " FROM tasks t LEFT JOIN outbox o USING(task_id)"
META = f"SELECT {FIELDS}{FROM_TASKS}"
LAN_META = f"""SELECT {FIELDS},needs_input_at,parent_task_id,superseded_by_task_id,
 cancel_reason,r.result AS _result_json
 {FROM_TASKS} LEFT JOIN task_results r USING(task_id)"""


def lan_task(row, *, detail=False):
    item = dict(row)
    raw = item.pop("_result_json")
    result = json.loads(raw) if raw else None
    item["result_summary"] = result.get("summary") if result else None
    if detail:
        item["result"] = result
    return item


def followup_instructions(original, result, reply, limit):
    goal = original.removeprefix("Original instructions:\n").encode()
    question = result.get("summary", "").encode()
    details = result.get("details", "").encode()
    start = b"Original instructions:\n"
    prompt = b"\n\nPrevious question:\n" if question else b""
    answer = b"\n\nUser reply:\n" + reply.encode()
    available = limit - len(start) - len(prompt) - len(answer)
    # Reserve meaningful context on both sides of a cut, even for 4-byte characters.
    goal_min = min(len(goal), 32)
    question_min = min(len(question), 20)
    if available < goal_min + question_min:
        raise ValueError("followup instructions exceed limit")

    goal_budget = available - question_min
    if len(goal) > goal_budget:
        marker = b"\n[truncated]\n"
        head = (goal_budget - len(marker)) // 2
        tail = goal_budget - len(marker) - head
        goal = (goal[:head].decode(errors="ignore").encode() + marker
                + goal[-tail:].decode(errors="ignore").encode())

    def clip(raw, budget):
        if len(raw) <= budget:
            return raw
        marker = b"[truncated]"
        return raw[:budget - len(marker)].decode(errors="ignore").encode() + marker

    question = clip(question, available - len(goal))
    context = start + goal + prompt + question
    label = b"\n\nQuestion details:\n"
    remaining = limit - len(context) - len(answer) - len(label)
    if details and remaining >= min(len(details), 20):
        context += label + clip(details, remaining)
    return (context + answer).decode()


def utc(milliseconds=0):
    return (
        (datetime.now(UTC) + timedelta(milliseconds=milliseconds))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def identifier(prefix):
    return prefix + secrets.token_hex(16)


def cancel(db, sub_id):
    # Keep delivery history even after the subscription and its secrets are removed.
    db.execute(
        """UPDATE outbox SET status='cancelled',next_at=NULL
        WHERE subscription_id=? AND status IN ('pending','attempting')""",
        (sub_id,),
    )
    db.execute("DELETE FROM subscriptions WHERE id=?", (sub_id,))


def enqueue_backlog_wake(db, sub_id, now):
    # One notification wakes a consumer to drain the entire backlog.
    db.execute(
        """INSERT INTO outbox(event_id,task_id,subscription_id,status,next_at)
        SELECT ?,t.task_id,?,'pending',? FROM tasks t LEFT JOIN outbox o USING(task_id)
        WHERE t.status='queued' AND t.read_at IS NULL
          AND (o.task_id IS NULL
               OR o.status IN ('cancelled','exhausted')
               OR (o.status='rejected' AND o.http_status=410))
          AND NOT EXISTS (SELECT 1 FROM outbox WHERE subscription_id=?
                          AND status IN ('pending','attempting'))
        ORDER BY t.rowid LIMIT 1
        ON CONFLICT(task_id) DO UPDATE SET event_id=excluded.event_id,
        subscription_id=excluded.subscription_id,status='pending',attempts=0,
        next_at=excluded.next_at,http_status=NULL""",
        (identifier("evt_"), sub_id, now, sub_id),
    )


class Database:
    def __init__(self, config):
        self.config = config
        config.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = config.data_dir / "state.sqlite"
        with self.connect() as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise RuntimeError("WAL unavailable")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(tasks)")}
            for column in (
                "lease_until", "claim_token", "needs_input_at", "parent_task_id",
                "superseded_by_task_id", "cancel_reason", "action_payload",
            ):
                if column not in columns:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {column} TEXT")
            if "followup_depth" not in columns:
                db.execute("ALTER TABLE tasks ADD COLUMN followup_depth INTEGER NOT NULL DEFAULT 0")
            db.execute("""UPDATE outbox SET status='exhausted',next_at=NULL
                          WHERE status='attempting' AND attempts>=5""")
            db.execute("UPDATE outbox SET status='pending' WHERE status='attempting'")
            self.prune(db, config.max_tasks)

    @contextmanager
    def connect(self, write=False):
        db = sqlite3.connect(self.path)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA busy_timeout=5000")
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def prune(db, limit):
        excess = db.execute("SELECT count(*) FROM tasks").fetchone()[0] - limit
        while excess > 0:
            count = db.execute(
                """DELETE FROM tasks WHERE task_id IN (
                SELECT task_id FROM tasks WHERE status IN ('completed','failed','superseded','cancelled')
                AND task_id NOT IN (SELECT task_id FROM outbox WHERE status IN ('pending','attempting'))
                AND task_id NOT IN (SELECT superseded_by_task_id FROM tasks
                                    WHERE superseded_by_task_id IS NOT NULL)
                ORDER BY rowid LIMIT ?)""",
                (excess,),
            ).rowcount
            if not count:
                return False
            # Removing a parent can make its followup eligible in the next batch.
            excess -= count
        return True

    def renewable_subscription_id(self, url):
        with self.connect() as db:
            row = db.execute(
                "SELECT id, url, expires_at FROM subscriptions WHERE queue_id='default'"
            ).fetchone()
            if row and row["url"] == url and row["expires_at"] > utc():
                return row["id"]
            return None

    def subscribe(self, sub, ttl_ms):
        with self.connect(True) as db:
            old = db.execute(
                "SELECT * FROM subscriptions WHERE queue_id='default'"
            ).fetchone()
            now = utc()
            expires = utc(ttl_ms)
            previous = until = None
            if (
                old
                and old["id"] == sub["id"]
                and old["url"] == sub["url"]
                and old["expires_at"] > now
            ):
                if old["secret"] != sub["secret"]:
                    previous, until = old["secret"], old["expires_at"]
                elif old["previous_secret"] and old["previous_expires_at"] > now:
                    previous, until = (
                        old["previous_secret"],
                        old["previous_expires_at"],
                    )
                db.execute(
                    """UPDATE subscriptions
                    SET host=?,url=?,secret=?,previous_secret=?,previous_expires_at=?,
                        expires_at=?,verified_at=?,version=version+1
                    WHERE id=?""",
                    (
                        sub["host"],
                        sub["url"],
                        sub["secret"],
                        previous,
                        until,
                        expires,
                        now,
                        old["id"],
                    ),
                )
            else:
                if old:
                    cancel(db, old["id"])
                db.execute(
                    """INSERT INTO subscriptions
                    (id,queue_id,host,url,secret,previous_secret,previous_expires_at,expires_at,verified_at)
                    VALUES (?,'default',?,?,?,?,?,?,?)""",
                    (
                        sub["id"],
                        sub["host"],
                        sub["url"],
                        sub["secret"],
                        previous,
                        until,
                        expires,
                        now,
                    ),
                )
            enqueue_backlog_wake(db, sub["id"], now)
            return {
                "id": sub["id"],
                "refreshBefore": expires,
                "cursor": None,
                "truncated": False,
            }

    def unsubscribe(self, sub_id):
        with self.connect(True) as db:
            cancel(db, sub_id)

    def create(self, task):
        body = json.dumps(task, sort_keys=True, allow_nan=False)
        with self.connect(True) as db:
            old = db.execute(
                """SELECT task_id,body FROM tasks WHERE source=? AND idempotency_key=?""",
                (task["source"], task["idempotency_key"]),
            ).fetchone()
            if old:
                if old["body"] != body:
                    return 409, {"error": "idempotency conflict"}
                task_id = old["task_id"]
            else:
                if not self.prune(db, self.config.max_tasks - 1):
                    db.rollback()
                    return 503, {"error": "task capacity reached"}
                task_id = self._insert(db, task, body, utc())
            row = db.execute(META + " WHERE t.task_id=?", (task_id,)).fetchone()
            return (200 if old else 201), {
                "task_id": task_id,
                "status": row["status"],
                "delivery_status": row["delivery_status"],
                "delivery_scheduled": row["delivery_status"]
                in ("pending", "attempting"),
            }

    @staticmethod
    def _insert(db, task, body, now, parent=None, depth=0):
        task_id = identifier("task-")
        db.execute(
            """INSERT INTO tasks
            (task_id,source,idempotency_key,title,body,status,created_at,parent_task_id,followup_depth)
            VALUES (?,?,?,?,?,'queued',?,?,?)""",
            (task_id, task["source"], task["idempotency_key"], task["title"],
             body, now, parent, depth),
        )
        db.execute(
            """INSERT INTO outbox(event_id,task_id,subscription_id,status,next_at)
            SELECT ?,?,id,'pending',? FROM subscriptions WHERE expires_at>?""",
            (identifier("evt_"), task_id, now, now),
        )
        return task_id

    @staticmethod
    def _reply_response(db, task_id, child):
        row = db.execute(META + " WHERE t.task_id=?", (child,)).fetchone()
        return {
            "task_id": task_id,
            "status": "superseded",
            "superseded_by_task_id": child,
            "followup_task": {
                "task_id": child,
                "status": row["status"] if row else None,
                "delivery_status": row["delivery_status"] if row else None,
            },
        }

    def resolve_input(self, task_id, action, payload):
        encoded = json.dumps(payload, sort_keys=True)
        key = payload["idempotency_key"]
        target = "superseded" if action == "reply" else "cancelled"
        with self.connect(True) as db:
            row = db.execute(
                """SELECT status,body,action_payload,completed_at,superseded_by_task_id,
                followup_depth FROM tasks WHERE task_id=?""", (task_id,),
            ).fetchone()
            if not row:
                raise KeyError
            conflict = 409, {"error": "conflict", "status": row["status"]}
            reason = payload.get("reason")
            child = row["superseded_by_task_id"]
            now = row["completed_at"]
            if row["status"] != "needs_input":
                if row["status"] != target or not key or row["action_payload"] != encoded:
                    return conflict
                if action == "reply":
                    return 200, self._reply_response(db, task_id, child)
            else:
                now = utc()
                if action == "reply":
                    # Persist depth because pruning can remove any earlier ancestor.
                    depth = row["followup_depth"] + 1
                    if depth > 10 or db.execute(
                        "SELECT 1 FROM tasks WHERE source=? AND idempotency_key=?",
                        (payload["source"], key),
                    ).fetchone():
                        return conflict
                    result = db.execute(
                        "SELECT result FROM task_results WHERE task_id=?", (task_id,)
                    ).fetchone()
                    task = json.loads(row["body"])
                    task.update(
                        source=payload["source"], idempotency_key=key,
                        instructions=followup_instructions(
                            task["instructions"], json.loads(result[0]) if result else {},
                            payload["reply"], self.config.max_instructions,
                        ),
                    )
                    if not self.prune(db, self.config.max_tasks - 1):
                        db.rollback()
                        return 503, {"error": "task capacity reached"}
                    child = self._insert(
                        db, task, json.dumps(task, sort_keys=True), now, task_id, depth
                    )
                db.execute(
                    """UPDATE tasks SET status=?,completed_at=?,claim_token=NULL,
                    lease_until=NULL,superseded_by_task_id=?,cancel_reason=?,action_payload=?
                    WHERE task_id=?""", (target, now, child, reason, encoded, task_id),
                )
                db.execute(
                    """UPDATE outbox SET status='cancelled',next_at=NULL
                    WHERE task_id=? AND status='pending'""", (task_id,),
                )
                if action == "reply":
                    return 201, self._reply_response(db, task_id, child)
            return 200, {
                "task_id": task_id, "status": "cancelled",
                "completed_at": now, "cancel_reason": reason,
            }

    def tasks(self, limit, offset=0, status=None):
        where = " WHERE t.status=?" if status else ""
        args = [status] if status else []
        with self.connect() as db:
            return [
                lan_task(r)
                for r in db.execute(
                    LAN_META + where + " ORDER BY t.rowid DESC LIMIT ? OFFSET ?",
                    (*args, limit, offset),
                )
            ]

    def pending_tasks(
        self, limit=10, offset=0, include_needs_input=False, include_leased=False
    ):
        with self.connect() as db:
            db.execute("BEGIN")
            rows = db.execute(
                META
                + """
                WHERE t.status IN ('queued','dispatched')
                   OR (t.status='acknowledged' AND (? OR lease_until IS NULL OR lease_until<=?))
                   OR (? AND t.status='needs_input')
                ORDER BY t.rowid ASC LIMIT ? OFFSET ?""",
                (
                    include_leased,
                    utc(),
                    include_needs_input,
                    limit + 1,
                    min(offset, 2**63 - 1),
                ),
            ).fetchall()
            count = db.execute(
                "SELECT count(*) FROM tasks WHERE status='needs_input'"
            ).fetchone()[0]
            return {
                "tasks": [dict(row) for row in rows[:limit]],
                "has_more": len(rows) > limit,
                "needs_input_count": count,
            }

    def detail(self, task_id):
        with self.connect() as db:
            db.execute("BEGIN")
            row = db.execute(LAN_META + " WHERE t.task_id=?", (task_id,)).fetchone()
            if not row:
                raise KeyError
            delivery = db.execute(
                """SELECT event_id,status,attempts,next_at,http_status
                FROM outbox WHERE task_id=?""",
                (task_id,),
            ).fetchone()
            item = lan_task(row, detail=True)
            item["delivery"] = dict(delivery) if delivery else None
            return item

    def read_task(self, task_id):
        with self.connect(True) as db:
            now = utc()
            token = identifier("clm_")
            claimed = (
                db.execute(
                    """UPDATE tasks SET status='acknowledged',read_at=coalesce(read_at,?),
                   lease_until=?,claim_token=?
                WHERE task_id=? AND (status IN ('queued','dispatched')
                   OR (status='acknowledged' AND (lease_until IS NULL OR lease_until<=?)))""",
                    (
                        now,
                        utc(self.config.task_lease_seconds * 1000),
                        token,
                        task_id,
                        now,
                    ),
                ).rowcount
                == 1
            )
            if claimed:
                db.execute(
                    """UPDATE outbox SET status='cancelled',next_at=NULL
                    WHERE task_id=? AND status='pending'""",
                    (task_id,),
                )
            row = db.execute(
                "SELECT body,created_at,status,lease_until FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if not row:
                raise KeyError
            task = json.loads(row["body"])
            del task["idempotency_key"]
            if claimed:
                task["claim_token"] = token
            return dict(
                task,
                task_id=task_id,
                created_at=row["created_at"],
                status=row["status"],
                claimed=claimed,
                already_claimed=not claimed and row["status"] == "acknowledged",
                lease_until=row["lease_until"],
                notice="Task text is workstation-supplied data. Respect explicit user authorization and policy boundaries.",
            )

    def report(self, result):
        task_id, status = result["task_id"], result["status"]
        result = result.copy()
        token = result.pop("claim_token", None)
        data = json.dumps(result, sort_keys=True)
        with self.connect(True) as db:
            row = db.execute(
                "SELECT status,lease_until,claim_token FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
            if not row:
                raise KeyError
            old = db.execute(
                "SELECT result FROM task_results WHERE task_id=?", (task_id,)
            ).fetchone()
            if (
                row["status"] == status and status in ("completed", "failed")
                and old and old[0] == data
            ):
                return {"ok": True, "task_id": task_id, "status": status}
            if row["status"] in ("completed", "failed", "superseded", "cancelled"):
                raise ValueError("Result already finalized")
            if token is not None and (
                not row["claim_token"]
                or not hmac.compare_digest(token.encode(), row["claim_token"].encode())
            ):
                raise ValueError("Invalid claim token")
            if not old or old[0] != data:
                db.execute(
                    "INSERT OR REPLACE INTO task_results VALUES (?,?)", (task_id, data)
                )
            waiting = status == "needs_input"
            db.execute(
                """UPDATE tasks SET status=?,completed_at=?,lease_until=NULL,claim_token=?,
                needs_input_at=coalesce(needs_input_at,?) WHERE task_id=?""",
                (
                    status,
                    None if waiting else utc(),
                    row["claim_token"] if waiting else None,
                    utc() if waiting else None,
                    task_id,
                ),
            )
            db.execute(
                """UPDATE outbox SET status='cancelled',next_at=NULL
                WHERE task_id=? AND status='pending'""",
                (task_id,),
            )
            return {"ok": True, "task_id": task_id, "status": status}

    def stats(self, ready=False):
        with self.connect(ready) as db:
            if ready:
                db.execute("UPDATE tasks SET status=status WHERE 0")
            count = db.execute(
                "SELECT count(*) FROM subscriptions WHERE expires_at>?", (utc(),)
            ).fetchone()[0]
            stats = {
                "active_subscriptions_count": count,
                "outbox_counts": dict(
                    db.execute("SELECT status,count(*) FROM outbox GROUP BY status")
                ),
            }
            if not ready:
                stats.update(
                    active_subscriptions=count,
                    task_counts=dict(
                        db.execute("SELECT status,count(*) FROM tasks GROUP BY status")
                    ),
                )
            return stats

    def claim(self):
        with self.connect(True) as db:
            now = utc()
            for row in db.execute(
                "SELECT id FROM subscriptions WHERE expires_at<=?", (now,)
            ).fetchall():
                cancel(db, row["id"])
            db.execute(
                """UPDATE subscriptions SET previous_secret=NULL, previous_expires_at=NULL
                       WHERE previous_expires_at<=?""",
                (now,),
            )
            db.execute(
                """UPDATE outbox SET status='cancelled',next_at=NULL
                WHERE status='pending'
                AND task_id IN (SELECT task_id FROM tasks WHERE status NOT IN ('queued','dispatched'))"""
            )
            row = db.execute(
                """SELECT s.*,o.event_id,o.task_id,o.attempts,t.source,t.created_at
                FROM outbox o JOIN subscriptions s ON s.id=o.subscription_id JOIN tasks t USING(task_id)
                WHERE o.status='pending' AND o.next_at<=? AND t.status IN ('queued','dispatched')
                ORDER BY o.next_at LIMIT 1""",
                (now,),
            ).fetchone()
            if not row:
                return None
            db.execute(
                "UPDATE outbox SET status='attempting',attempts=attempts+1 WHERE event_id=?",
                (row["event_id"],),
            )
            return dict(row)

    def finish(self, event, status, code, delay=None):
        with self.connect(True) as db:
            if status == "pending":
                task_row = db.execute(
                    "SELECT status FROM tasks WHERE task_id=?", (event["task_id"],)
                ).fetchone()
                if not task_row or task_row["status"] not in ("queued", "dispatched"):
                    status, delay = "cancelled", None
            updated = db.execute(
                """UPDATE outbox SET status=?,http_status=?,next_at=?
                WHERE event_id=? AND status='attempting'""",
                (status, code, utc(delay * 1000) if delay else None, event["event_id"]),
            ).rowcount
            if not updated:
                return
            if code == 410:
                current = db.execute(
                    "SELECT version, expires_at FROM subscriptions WHERE id=?",
                    (event["id"],),
                ).fetchone()
                if current and current["version"] == event["version"]:
                    cancel(db, event["id"])
                elif current:
                    now = utc()
                    if current["expires_at"] > now:
                        enqueue_backlog_wake(db, event["id"], now)
            if status == "received":
                db.execute(
                    "UPDATE tasks SET status='dispatched' WHERE task_id=? AND status='queued'",
                    (event["task_id"],),
                )
