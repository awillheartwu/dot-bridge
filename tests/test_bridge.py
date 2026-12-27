import base64
from concurrent.futures import ThreadPoolExecutor
import hmac
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import UTC, datetime, timedelta
from email.message import Message
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from bridge_mcp import lan_api, mcp_handler, server, signing, webhook
from bridge_mcp.config import Config
from bridge_mcp.db import Database, utc
from cli import dot_bridge as cli


TOKEN = "a" * 64
HOST = "connectors.api.openai.com"
URL = f"https://{HOST}/events"
FIXED_NOW = datetime(2026, 12, 28, 0, 0, 0, tzinfo=UTC)


def webhook_secret(key):
    return "whsec_" + base64.b64encode(key).decode()


SECRET_A = webhook_secret(b"a" * 32)
SECRET_B = webhook_secret(b"b" * 32)


OLD_SCHEMA = """
CREATE TABLE tasks(
 task_id TEXT PRIMARY KEY, source TEXT NOT NULL, idempotency_key TEXT NOT NULL,
 title TEXT NOT NULL, body TEXT NOT NULL, status TEXT NOT NULL,
 created_at TEXT NOT NULL, read_at TEXT, completed_at TEXT,
 UNIQUE(source,idempotency_key)
);
CREATE TABLE task_results(
 task_id TEXT PRIMARY KEY REFERENCES tasks ON DELETE CASCADE, result TEXT NOT NULL
);
CREATE TABLE subscriptions(
 id TEXT PRIMARY KEY, queue_id TEXT UNIQUE NOT NULL, host TEXT NOT NULL,
 url TEXT NOT NULL, secret TEXT NOT NULL, previous_secret TEXT, previous_expires_at TEXT,
 expires_at TEXT NOT NULL, verified_at TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE outbox(
 event_id TEXT PRIMARY KEY, task_id TEXT UNIQUE NOT NULL REFERENCES tasks ON DELETE CASCADE,
 subscription_id TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
 next_at TEXT, http_status INTEGER
);
CREATE INDEX due ON outbox(status,next_at);
"""


class FixedDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return FIXED_NOW if tz is None else FIXED_NOW.astimezone(tz)


def make_config(data_dir, **overrides):
    values = dict(
        token=TOKEN,
        data_dir=Path(data_dir),
        mcp_port=8765,
        lan_port=8766,
        hosts=frozenset({HOST}),
        allow_private=False,
        ttl=3600,
        max_tasks=2000,
        max_instructions=65536,
        log_level="INFO",
        task_lease_seconds=900,
    )
    values.update(overrides)
    return Config(**values)


def make_subscription(sub_id, secret=SECRET_A, url=URL):
    return {"id": sub_id, "host": HOST, "url": url, "secret": secret}


def new_task(db, key, **overrides):
    payload = {
        "source": "t3",
        "idempotency_key": key,
        "title": f"Task {key}",
        "instructions": "Complete this task",
        "context": {},
        "reply_hint": "",
    }
    payload.update(overrides)
    code, data = lan_api.create(db, payload)
    if code not in (200, 201):
        raise AssertionError(f"unexpected create response: {code} {data}")
    return data["task_id"]


class BridgeCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="dot-bridge-test-")
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        self.config = make_config(self.data_dir)

    def make_db(self, **overrides):
        return Database(make_config(self.data_dir, **overrides))


class TestSigning(BridgeCase):
    def test_secret_length_boundaries(self):
        for length in (24, 64):
            key = bytes(range(length))
            secret = webhook_secret(key)
            self.assertEqual(signing.decode(secret), key)

        key64 = base64.b64encode(b"x" * 64).decode()
        invalid = (
            None,
            base64.b64encode(b"x" * 24).decode(),
            "whsec_" + base64.b64encode(b"x" * 23).decode(),
            "whsec_" + base64.b64encode(b"x" * 65).decode(),
            "whsec_***",
            "whsec_" + key64.rstrip("="),
        )
        for secret in invalid:
            with self.subTest(secret=secret), self.assertRaises(ValueError):
                signing.decode(secret)

    def test_single_and_rotated_signatures(self):
        current = b"c" * 32
        previous = b"p" * 32
        sub = {
            "id": "sub_" + "1" * 32,
            "secret": webhook_secret(current),
            "previous_secret": webhook_secret(previous),
            "previous_expires_at": utc(60_000),
        }
        body = b'{"kind":"task_dispatch","task_id":"task-0123456789abcdef0123456789abcdef"}'
        with patch("bridge_mcp.signing.time.time", return_value=1_767_225_600):
            headers = signing.headers(sub, "evt_test", body, utc())

        timestamp = "1767225600"
        signed = f"evt_test.{timestamp}.".encode("ascii") + body

        def signature(key):
            digest = hmac.digest(key, signed, "sha256")
            return "v1," + base64.b64encode(digest).decode("ascii")

        self.assertEqual(headers["webhook-id"], "evt_test")
        self.assertEqual(headers["webhook-timestamp"], timestamp)
        self.assertEqual(headers["Content-Type"], "application/json")
        self.assertEqual(headers["X-MCP-Subscription-Id"], sub["id"])
        self.assertEqual(
            headers["webhook-signature"], f"{signature(current)} {signature(previous)}"
        )

        sub["previous_expires_at"] = utc(-1_000)
        with patch("bridge_mcp.signing.time.time", return_value=1_767_225_600):
            expired = signing.headers(sub, "evt_test", body, utc())
        self.assertEqual(expired["webhook-signature"], signature(current))


class TestMcpDiscoveryAndSubscription(BridgeCase):
    def test_discovery_defaults_and_subscription(self):
        db = self.make_db()

        def rpc(rpc_id, method, params):
            return mcp_handler.handle(
                db,
                {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params},
            )

        code, initialized = rpc(
            1, "initialize", {"protocolVersion": "2026-07-28"}
        )
        self.assertEqual(code, 200)
        result = initialized["result"]
        self.assertEqual(result["protocolVersion"], "2026-07-28")
        self.assertEqual(result["capabilities"], {"tools": {}, "events": {}})
        self.assertEqual(result["serverInfo"]["name"], "dot-bridge")

        code, discovered = rpc(2, "server/discover", None)
        self.assertEqual(code, 200)
        self.assertEqual(
            discovered["result"]["supportedVersions"],
            ["2026-07-28", "2025-03-26"],
        )
        self.assertEqual(discovered["result"]["capabilities"], result["capabilities"])

        code, events = rpc(3, "events/list", None)
        self.assertEqual(code, 200)
        event = events["result"]["events"][0]
        self.assertEqual(event["name"], "task.dispatched")
        self.assertTrue(event["description"])
        self.assertEqual(event["delivery"], ["webhook"])

        params = {
            "name": "task.dispatched",
            "arguments": {"queue_id": "default"},
            "delivery": {"mode": "webhook", "url": URL, "secret": SECRET_A},
            "ttlMs": None,
        }
        with patch.object(mcp_handler.webhook, "verify", return_value=None) as verify:
            code, subscribed = rpc(4, "events/subscribe", params)
        self.assertEqual(code, 200)
        sub = subscribed["result"]
        self.assertRegex(sub["id"], r"^sub_[a-f0-9]{32}$")
        self.assertIsNone(sub["cursor"])
        self.assertFalse(sub["truncated"])
        verify.assert_called_once()
        with db.connect() as conn:
            row = conn.execute(
                "SELECT url, secret, expires_at, verified_at FROM subscriptions WHERE id=?",
                (sub["id"],),
            ).fetchone()
        self.assertEqual(row["url"], URL)
        self.assertEqual(row["secret"], SECRET_A)
        verified_at = datetime.fromisoformat(row["verified_at"].replace("Z", "+00:00"))
        expires_at = datetime.fromisoformat(row["expires_at"].replace("Z", "+00:00"))
        self.assertAlmostEqual(
            (expires_at - verified_at).total_seconds(), self.config.ttl, delta=0.01
        )

        with patch.object(
            mcp_handler.webhook, "verify", side_effect=webhook.VerificationError
        ):
            code, failed = rpc(5, "events/subscribe", params)
        self.assertEqual(code, 200)
        self.assertEqual(failed["error"]["code"], -32015)
        self.assertEqual(failed["error"]["data"], {"reason": "challenge_failed"})
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0], 1)

    def test_late_410_does_not_remove_renewed_subscription(self):
        db = self.make_db()
        sub_id = "sub_" + "1" * 32
        db.subscribe(make_subscription(sub_id), 60_000)
        task_id = new_task(db, "stale-410")
        stale_event = db.claim()
        self.assertEqual(stale_event["version"], 1)

        renewed = db.subscribe(make_subscription(sub_id, SECRET_B), 120_000)
        self.assertEqual(renewed["id"], sub_id)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT version, secret, previous_secret FROM subscriptions WHERE id=?",
                (sub_id,),
            ).fetchone()
        self.assertEqual(row["version"], 2)
        self.assertEqual(row["secret"], SECRET_B)
        self.assertEqual(row["previous_secret"], SECRET_A)

        db.finish(stale_event, "rejected", 410)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT version FROM subscriptions WHERE id=?", (sub_id,)
            ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["version"], 2)
        self.assertIsNone(db.detail(task_id)["delivery"]["http_status"])

        current_event = db.claim()
        self.assertEqual(current_event["task_id"], task_id)
        self.assertNotEqual(current_event["event_id"], stale_event["event_id"])
        self.assertEqual(current_event["attempts"], 0)
        self.assertIsNone(db.claim())
        self.assertEqual(current_event["version"], 2)
        db.finish(current_event, "rejected", 410)
        with db.connect() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0], 0)

    def test_challenge_verification_and_failed_renewal_preserves_sub(self):
        db = self.make_db()
        captured = {}

        class FakeSocket:
            def settimeout(self, _timeout):
                pass

            def fileno(self):
                return 3

            def shutdown(self, _how):
                pass

            def close(self):
                pass

        class FakeResponse:
            def __init__(self, status, payload):
                self.status = status
                self._raw = json.dumps(payload).encode()

            def read(self, _limit=-1):
                return self._raw

            def getheader(self, _name):
                return None

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class FakeConn:
            def __init__(self, host, timeout=None):
                self.host = host
                self.sock = None
                self.body = b""

            def request(self, method, target, body, headers):
                self.body = body
                captured["method"] = method
                captured["target"] = target
                captured["headers"] = headers

            def getresponse(self):
                payload = json.loads(self.body.decode())
                if captured.get("bad_echo"):
                    return FakeResponse(200, {"challenge": "wrong-nonce"})
                return FakeResponse(200, {"challenge": payload["challenge"]})

            def close(self):
                pass

        params = {
            "name": "task.dispatched",
            "arguments": {"queue_id": "default"},
            "delivery": {"mode": "webhook", "url": URL, "secret": SECRET_A},
            "ttlMs": 60_000,
        }
        with (
            patch.object(webhook, "connect", return_value=FakeSocket()),
            patch.object(webhook.http.client, "HTTPSConnection", FakeConn),
        ):
            code, ok = mcp_handler.handle(
                db,
                {"jsonrpc": "2.0", "id": 10, "method": "events/subscribe", "params": params},
            )
            self.assertEqual(code, 200)
            sub_id = ok["result"]["id"]
            self.assertEqual(captured["method"], "POST")
            self.assertEqual(captured["headers"]["X-MCP-Subscription-Id"], sub_id)

            with db.connect() as conn:
                before = dict(
                    conn.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
                )

            captured["bad_echo"] = True
            code, fail = mcp_handler.handle(
                db,
                {
                    "jsonrpc": "2.0",
                    "id": 11,
                    "method": "events/subscribe",
                    "params": {
                        **params,
                        "delivery": {"mode": "webhook", "url": URL, "secret": SECRET_B},
                    },
                },
            )
            self.assertEqual(code, 200)
            self.assertEqual(fail["error"]["code"], -32015)

            with db.connect() as conn:
                after = dict(
                    conn.execute("SELECT * FROM subscriptions WHERE id=?", (sub_id,)).fetchone()
                )
            self.assertEqual(after, before)


class TestLanApi(BridgeCase):
    def test_authorized_rejects_missing_wrong_and_multiple_headers(self):
        valid = Message()
        valid.add_header("Authorization", f"Bearer {self.config.token}")
        self.assertTrue(lan_api.authorized(valid, self.config))
        self.assertFalse(lan_api.authorized(Message(), self.config))

        wrong = Message()
        wrong.add_header("Authorization", "Bearer " + "b" * 64)
        self.assertFalse(lan_api.authorized(wrong, self.config))

        multiple = Message()
        multiple.add_header("Authorization", f"Bearer {self.config.token}")
        multiple.add_header("Authorization", f"Bearer {self.config.token}")
        self.assertFalse(lan_api.authorized(multiple, self.config))

    def test_task_idempotency_and_validation(self):
        db = self.make_db()
        payload = {
            "source": "t3",
            "idempotency_key": "idem-1",
            "title": "First",
            "instructions": "Do the work",
        }

        def post(body):
            return lan_api.handle(db, "POST", "/api/tasks", lambda: body)

        code, created = post(payload)
        self.assertEqual(code, 201)
        self.assertRegex(created["task_id"], r"^task-[a-f0-9]{32}$")
        self.assertEqual(created["status"], "queued")
        self.assertFalse(created["delivery_scheduled"])

        code, replayed = post(payload)
        self.assertEqual(code, 200)
        self.assertEqual(replayed, created)

        code, other_source = post({**payload, "source": "manual"})
        self.assertEqual(code, 201)
        self.assertNotEqual(other_source["task_id"], created["task_id"])

        code, conflict = post({**payload, "instructions": "Different"})
        self.assertEqual(code, 409)
        self.assertEqual(conflict, {"error": "idempotency conflict"})

        with self.assertRaises(ValueError):
            post({**payload, "idempotency_key": "bad-source", "source": "shell"})
        for field, value in (
            ("idempotency_key", "x" * 257),
            ("title", "x" * 1025),
            ("instructions", "x" * (self.config.max_instructions + 1)),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                post({**payload, "idempotency_key": f"overlong-{field}", field: value})

    def test_server_handler_rejects_unauthenticated_lan_requests(self):
        db = self.make_db()
        read_called = False

        def make_handler(method, path, auth=None):
            h = server.Handler.__new__(server.Handler)
            h.server = SimpleNamespace(db=db, worker=SimpleNamespace(is_alive=lambda: True), mcp=False)
            h.command = method
            h.path = path
            h.headers = Message()
            if auth is not None:
                h.headers.add_header("Authorization", auth)

            def fake_read():
                nonlocal read_called
                read_called = True
                return {
                    "source": "t3",
                    "idempotency_key": "handler-auth-test",
                    "title": "Authed",
                    "instructions": "Run",
                }

            h.read_json = fake_read
            return h

        for method, path, auth in (
            ("GET", "/api/status", None),
            ("POST", "/api/tasks", "Bearer " + "b" * 64),
        ):
            code, body = make_handler(method, path, auth).route()
            self.assertEqual(code, 401)
            self.assertEqual(body, {"error": "unauthorized"})
        self.assertFalse(read_called)
        self.assertEqual(db.stats()["task_counts"], {})

        code, created = make_handler("POST", "/api/tasks", f"Bearer {TOKEN}").route()
        self.assertEqual(code, 201)
        self.assertTrue(read_called)
        self.assertRegex(created["task_id"], r"^task-[a-f0-9]{32}$")


class TestMigrationAndClaimLease(BridgeCase):
    def test_old_schema_migration_is_idempotent(self):
        db_path = self.data_dir / "state.sqlite"
        task_id = "task-" + "a" * 32
        body = json.dumps(
            {
                "source": "manual",
                "idempotency_key": "legacy-key",
                "title": "Legacy",
                "instructions": "Preserve me",
                "context": {},
                "reply_hint": "",
            },
            sort_keys=True,
        )
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(OLD_SCHEMA)
            conn.execute(
                """INSERT INTO tasks
                (task_id, source, idempotency_key, title, body, status, created_at, read_at, completed_at)
                VALUES (?, 'manual', 'legacy-key', 'Legacy', ?, 'queued', ?, NULL, NULL)""",
                (task_id, body, utc()),
            )
            conn.commit()
        finally:
            conn.close()

        first = Database(self.config)
        with first.connect() as conn:
            columns_before = [dict(row) for row in conn.execute("PRAGMA table_info(tasks)")]
            row_before = dict(
                conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            )
        names = {column["name"] for column in columns_before}
        self.assertTrue({"lease_until", "claim_token"} <= names)
        for field in ("needs_input_at", "parent_task_id", "superseded_by_task_id",
                      "cancel_reason", "action_payload"):
            self.assertIsNone(row_before[field])
        self.assertIsNone(first.detail(task_id)["result_summary"])
        self.assertEqual(row_before["body"], body)
        self.assertEqual(row_before["status"], "queued")

        second = Database(self.config)
        with second.connect() as conn:
            columns_after = [dict(row) for row in conn.execute("PRAGMA table_info(tasks)")]
            row_after = dict(
                conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            )
        self.assertEqual(columns_after, columns_before)
        self.assertEqual(row_after, row_before)

    def test_exclusive_claim_lease_and_claim_token(self):
        db = self.make_db()
        task_id = new_task(db, "claim-work")

        first = mcp_handler.call(db, "get_task", {"task_id": task_id})
        self.assertTrue(first["claimed"])
        self.assertFalse(first["already_claimed"])
        self.assertRegex(first["claim_token"], r"^clm_[a-f0-9]{32}$")
        token_a = first["claim_token"]
        read_at = db.detail(task_id)["read_at"]

        second = mcp_handler.call(db, "get_task", {"task_id": task_id})
        self.assertFalse(second["claimed"])
        self.assertTrue(second["already_claimed"])
        self.assertNotIn("claim_token", second)
        self.assertEqual(second["lease_until"], first["lease_until"])

        with db.connect() as conn:
            conn.execute(
                "UPDATE tasks SET lease_until=? WHERE task_id=?", (utc(-1_000), task_id)
            )
        replaced = mcp_handler.call(db, "get_task", {"task_id": task_id})
        self.assertTrue(replaced["claimed"])
        self.assertFalse(replaced["already_claimed"])
        token_b = replaced["claim_token"]
        self.assertNotEqual(token_b, token_a)
        self.assertEqual(db.detail(task_id)["read_at"], read_at)

        needs = mcp_handler.call(
            db,
            "report_task_result",
            {
                "task_id": task_id,
                "claim_token": token_b,
                "status": "needs_input",
                "summary": "Need an answer",
            },
        )
        self.assertEqual(needs, {"ok": True, "task_id": task_id, "status": "needs_input"})
        waiting = mcp_handler.call(db, "get_task", {"task_id": task_id})
        self.assertFalse(waiting["claimed"])
        self.assertFalse(waiting["already_claimed"])
        self.assertNotIn("claim_token", waiting)

        with self.assertRaisesRegex(ValueError, "Invalid claim token"):
            mcp_handler.call(
                db,
                "report_task_result",
                {
                    "task_id": task_id,
                    "claim_token": token_a,
                    "status": "completed",
                    "summary": "Stale completion",
                },
            )
        self.assertEqual(db.detail(task_id)["status"], "needs_input")

        completion = {
            "task_id": task_id,
            "claim_token": token_b,
            "status": "completed",
            "summary": "Done",
            "details": "Finished safely",
        }
        completed = mcp_handler.call(db, "report_task_result", completion)
        self.assertEqual(completed, {"ok": True, "task_id": task_id, "status": "completed"})
        detail = db.detail(task_id)
        self.assertEqual(detail["status"], "completed")
        self.assertIsNone(detail["lease_until"])
        self.assertIsNotNone(detail["completed_at"])
        self.assertNotIn("claim_token", detail["result"])
        with db.connect() as conn:
            row = conn.execute(
                "SELECT lease_until, claim_token FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        self.assertIsNone(row["lease_until"])
        self.assertIsNone(row["claim_token"])

        completed_at = detail["completed_at"]
        replayed = mcp_handler.call(db, "report_task_result", completion)
        self.assertEqual(replayed, completed)
        self.assertEqual(db.detail(task_id)["completed_at"], completed_at)
        self.assertEqual(db.detail(task_id)["result"], detail["result"])

        legacy_id = new_task(db, "legacy-client")
        self.assertTrue(
            mcp_handler.call(db, "get_task", {"task_id": legacy_id})["claimed"]
        )
        legacy = mcp_handler.call(
            db,
            "report_task_result",
            {"task_id": legacy_id, "status": "completed", "summary": "Legacy accepted"},
        )
        self.assertEqual(legacy["status"], "completed")

    def test_concurrent_claim_terminal_immutability_and_tools_schema(self):
        db = self.make_db()
        task_id = new_task(db, "race-claim")
        barrier = threading.Barrier(2)
        results = []

        def worker():
            barrier.wait()
            results.append(mcp_handler.call(db, "get_task", {"task_id": task_id}))

        threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(len(results), 2)
        winners = [r for r in results if r["claimed"]]
        losers = [r for r in results if not r["claimed"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 1)
        self.assertTrue(losers[0]["already_claimed"])
        self.assertNotIn("claim_token", losers[0])

        win_token = winners[0]["claim_token"]
        mcp_handler.call(
            db,
            "report_task_result",
            {"task_id": task_id, "claim_token": win_token, "status": "completed", "summary": "final"},
        )
        with self.assertRaisesRegex(ValueError, "Result already finalized"):
            mcp_handler.call(
                db,
                "report_task_result",
                {"task_id": task_id, "claim_token": win_token, "status": "failed", "summary": "mutate"},
            )

        _, listed = mcp_handler.handle(
            db, {"jsonrpc": "2.0", "id": 99, "method": "tools/list", "params": {}}
        )
        tools = {tool["name"]: tool for tool in listed["result"]["tools"]}
        self.assertIn("claim_token", tools["report_task_result"]["inputSchema"]["properties"])
        self.assertNotIn("claim_token", tools["report_task_result"]["inputSchema"]["required"])
        self.assertTrue(
            {"limit", "offset", "include_needs_input", "include_leased"}
            <= set(tools["list_pending_tasks"]["inputSchema"]["properties"])
        )


class TestPendingTasksAndBacklog(BridgeCase):
    def test_pending_list_fifo_pagination_and_filters(self):
        db = self.make_db()
        task_ids = [new_task(db, f"pending-{index}") for index in range(1, 8)]
        t1, t2, t3, t4, t5, t6, t7 = task_ids

        mcp_handler.call(
            db,
            "report_task_result",
            {"task_id": t2, "status": "completed", "summary": "done"},
        )
        claimed = mcp_handler.call(db, "get_task", {"task_id": t3})
        self.assertTrue(claimed["claimed"])
        mcp_handler.call(
            db,
            "report_task_result",
            {"task_id": t5, "status": "failed", "summary": "failed"},
        )
        mcp_handler.call(
            db,
            "report_task_result",
            {"task_id": t6, "status": "needs_input", "summary": "waiting"},
        )

        page_one = mcp_handler.call(db, "list_pending_tasks", {"limit": 2})
        self.assertEqual([task["task_id"] for task in page_one["tasks"]], [t1, t4])
        self.assertTrue(page_one["has_more"])
        self.assertEqual(page_one["needs_input_count"], 1)

        page_two = mcp_handler.call(
            db, "list_pending_tasks", {"limit": 2, "offset": 2}
        )
        self.assertEqual([task["task_id"] for task in page_two["tasks"]], [t7])
        self.assertFalse(page_two["has_more"])
        self.assertEqual(page_two["needs_input_count"], 1)

        expanded = mcp_handler.call(
            db,
            "list_pending_tasks",
            {"limit": 10, "include_needs_input": True, "include_leased": True},
        )
        self.assertEqual(
            [task["task_id"] for task in expanded["tasks"]],
            [t1, t3, t4, t6, t7],
        )
        for task in expanded["tasks"]:
            self.assertNotIn("claim_token", task)

    def test_resubscribe_coalesces_backlog_and_skips_settled(self):
        db = self.make_db()
        sub1 = "sub_" + "1" * 32
        db.subscribe(make_subscription(sub1), 60_000)

        claimed_before = new_task(db, "claimed-before")
        self.assertTrue(
            mcp_handler.call(db, "get_task", {"task_id": claimed_before})["claimed"]
        )
        completed = new_task(db, "completed-before")
        failed = new_task(db, "failed-before")
        needs_input = new_task(db, "needs-input-before")
        for task_id, status in (
            (completed, "completed"),
            (failed, "failed"),
            (needs_input, "needs_input"),
        ):
            mcp_handler.call(
                db,
                "report_task_result",
                {"task_id": task_id, "status": status, "summary": status},
            )
        queued_before = new_task(db, "queued-before")

        db.unsubscribe(sub1)
        self.assertEqual(db.detail(queued_before)["delivery"]["status"], "cancelled")
        claimed_later = new_task(db, "claimed-while-disconnected")
        self.assertTrue(
            mcp_handler.call(db, "get_task", {"task_id": claimed_later})["claimed"]
        )
        backlog_one = new_task(db, "backlog-one")
        backlog_two = new_task(db, "backlog-two")

        def pending_events():
            with db.connect() as conn:
                return [
                    dict(row)
                    for row in conn.execute(
                        "SELECT * FROM outbox WHERE status IN ('pending','attempting')"
                    )
                ]

        sub2 = "sub_" + "2" * 32
        db.subscribe(make_subscription(sub2), 60_000)
        pending = pending_events()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["task_id"], queued_before)
        first_event_id = pending[0]["event_id"]

        rejected_event = db.claim()
        self.assertEqual(rejected_event["task_id"], queued_before)
        db.finish(rejected_event, "rejected", 410)
        with db.connect() as conn:
            self.assertEqual(
                conn.execute("SELECT count(*) FROM subscriptions").fetchone()[0], 0
            )

        terminal_after = new_task(db, "terminal-after-410")
        mcp_handler.call(
            db,
            "report_task_result",
            {"task_id": terminal_after, "status": "completed", "summary": "done"},
        )
        backlog_three = new_task(db, "backlog-three")

        sub3 = "sub_" + "3" * 32
        db.subscribe(make_subscription(sub3), 60_000)
        pending = pending_events()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["task_id"], queued_before)
        self.assertEqual(pending[0]["subscription_id"], sub3)
        self.assertEqual(pending[0]["attempts"], 0)
        self.assertIsNone(pending[0]["http_status"])
        self.assertNotEqual(pending[0]["event_id"], first_event_id)
        fifo = mcp_handler.call(db, "list_pending_tasks", {"limit": 10})
        self.assertEqual(
            [t["task_id"] for t in fifo["tasks"]],
            [queued_before, backlog_one, backlog_two, backlog_three],
        )
        settled = {
            claimed_before,
            completed,
            failed,
            needs_input,
            claimed_later,
            terminal_after,
        }
        self.assertTrue(settled.isdisjoint({row["task_id"] for row in pending}))


class TestWebhook(BridgeCase):
    def test_callback_allowlist_and_retry_after(self):
        self.assertEqual(
            webhook.callback(f"{URL}?queue=default", self.config),
            (HOST, "/events?queue=default"),
        )
        self.assertEqual(
            webhook.callback(f"https://{HOST}:443/events", self.config),
            (HOST, "/events"),
        )
        for bad_url in (
            f"http://{HOST}/events",
            "https://example.com/events",
            f"https://user:pass@{HOST}/events",
            f"https://user@{HOST}/events",
            f"https://{HOST}:8443/events",
        ):
            with self.subTest(url=bad_url), self.assertRaises(ValueError):
                webhook.callback(bad_url, self.config)

        with patch("bridge_mcp.webhook.datetime", FixedDateTime):
            self.assertEqual(webhook.retry_after_seconds(" 7 "), 7)
            self.assertEqual(webhook.retry_after_seconds("0"), 1)
            self.assertEqual(webhook.retry_after_seconds("301"), 300)
            self.assertEqual(webhook.retry_after_seconds("9" * 400), 300)
            future = format_datetime(FIXED_NOW + timedelta(seconds=42), usegmt=True)
            self.assertEqual(webhook.retry_after_seconds(future), 42)
            past = format_datetime(FIXED_NOW - timedelta(seconds=30), usegmt=True)
            self.assertEqual(webhook.retry_after_seconds(past), 1)
            far = format_datetime(FIXED_NOW + timedelta(seconds=600), usegmt=True)
            self.assertEqual(webhook.retry_after_seconds(far), 300)
            self.assertIsNone(webhook.retry_after_seconds("invalid"))
            self.assertIsNone(webhook.retry_after_seconds("-5"))

    def test_deliver_backoff_and_exhaustion(self):
        db = self.make_db()
        event = {
            "event_id": "evt_" + "1" * 32,
            "task_id": "task-" + "2" * 32,
            "queue_id": "default",
            "source": "t3",
            "created_at": utc(),
            "attempts": 0,
        }
        cases = (
            ((429, None), 0, ("pending", 429, 5)),
            ((503, None), 1, ("pending", 503, 15)),
            ((500, None), 2, ("pending", 500, 45)),
            ((502, None), 3, ("pending", 502, 120)),
            ((429, 20), 0, ("pending", 429, 20)),
            ((503, 2), 1, ("pending", 503, 15)),
            ((500, 999), 3, ("pending", 500, 300)),
            ((503, None), 4, ("exhausted", 503, None)),
        )
        for (code, retry_after), attempts, expected in cases:
            event["attempts"] = attempts
            with patch.object(
                webhook, "_post_bounded", return_value=(code, retry_after)
            ):
                with self.subTest(code=code, attempts=attempts, retry_after=retry_after):
                    self.assertEqual(webhook.deliver(db, event), expected)

    def test_backoff_persists_next_at_and_skips_settled_late_retry(self):
        db = self.make_db()
        db.subscribe(make_subscription("sub_" + "9" * 32), 60_000)
        task_id = new_task(db, "retry-persist")

        first = db.claim()
        self.assertIsNotNone(first)
        with patch.object(webhook, "_post_bounded", return_value=(429, 25)):
            outcome = webhook.deliver(db, first)
        self.assertEqual(outcome, ("pending", 429, 25))
        db.finish(first, *outcome)

        # Not claimable before next_at arrives.
        self.assertIsNone(db.claim())
        delivery = db.detail(task_id)["delivery"]
        self.assertEqual(delivery["status"], "pending")
        self.assertEqual(delivery["http_status"], 429)
        self.assertEqual(delivery["attempts"], 1)

        # Once due, re-claims the exact same event_id.
        with db.connect(True) as conn:
            conn.execute("UPDATE outbox SET next_at=? WHERE task_id=?", (utc(-1_000), task_id))
        second = db.claim()
        self.assertIsNotNone(second)
        self.assertEqual(second["event_id"], first["event_id"])
        self.assertEqual(second["attempts"], 1)
        self.assertEqual(db.detail(task_id)["delivery"]["attempts"], 2)

        # If task is claimed/completed while in-flight, late retry cancels instead of re-queueing.
        mcp_handler.call(db, "get_task", {"task_id": task_id})
        db.finish(second, "pending", 503, 15)
        final_delivery = db.detail(task_id)["delivery"]
        self.assertEqual(final_delivery["status"], "cancelled")
        self.assertIsNone(final_delivery["next_at"])


class HttpCase(BridgeCase):
    def _dispatch_http(self, db, method, path, headers=None, body=b"", mcp=False):
        import io

        h = server.Handler.__new__(server.Handler)
        h.server = SimpleNamespace(
            db=db, worker=SimpleNamespace(is_alive=lambda: True), mcp=mcp
        )
        h.command = method
        h.path = path
        h.request_version = "HTTP/1.1"
        h.headers = Message()
        for k, v in headers or []:
            h.headers.add_header(k, v)
        if body:
            h.headers.add_header("Content-Length", str(len(body)))
        h.rfile = io.BytesIO(body)
        h.wfile = io.BytesIO()
        status_out = {}
        sent_headers = {}

        def fake_send_response(code, _msg=None):
            status_out["code"] = code

        def fake_send_header(key, value):
            sent_headers[key] = value

        h.send_response = fake_send_response
        h.send_header = fake_send_header
        h.end_headers = lambda: None
        h.process()
        return status_out["code"], sent_headers, h.wfile.getvalue()

class TestInputCli(unittest.TestCase):
    task_id = "task-" + "1" * 32

    def invoke(self, args, response=None):
        with (
            patch.dict(cli.os.environ, DOT_BRIDGE_URL="https://bridge.example", DOT_BRIDGE_TOKEN=TOKEN),
            patch.object(cli.sys, "argv", ["dot-bridge", *args]),
            patch.object(cli.sys, "stdin", io.StringIO("from stdin")),
            patch.object(cli.sys, "stdout", io.StringIO()) as output,
            patch.object(cli.sys, "stderr", io.StringIO()),
            patch.object(cli, "request", side_effect=[response]) as request,
        ):
            cli.main()
            return request.call_args.args[2:], json.loads(output.getvalue())

    def test_actions(self):
        path = "tasks/" + self.task_id
        (route, data), _ = self.invoke(["reply", self.task_id, "--stdin"])
        self.assertEqual(route, path + "/reply")
        self.assertEqual(data["source"], "t3")
        self.assertEqual(data["reply"], "from stdin")
        self.assertRegex(data["idempotency_key"], r"^[0-9a-f]{32}$")
        args, _ = self.invoke(["reply", self.task_id, "--reply", "yes", "--source", "manual",
                               "--idempotency-key", "key"])
        self.assertEqual(args, (route, dict(reply="yes", source="manual", idempotency_key="key")))
        for options, expected in (([], {}), (["--reason", "done", "--idempotency-key", "key"],
                                              dict(reason="done", idempotency_key="key"))):
            args, _ = self.invoke(["cancel", self.task_id, *options])
            self.assertEqual(args, (path + "/cancel", expected))
        for args in (["reply", self.task_id], ["reply", self.task_id, "--reply", "x", "--stdin"],
                     ["reply", "invalid", "--stdin"], ["cancel", "invalid"]):
            with self.assertRaises(SystemExit):
                self.invoke(args)

    def test_wait(self):
        for status in ("completed", "failed", "needs_input", "superseded", "cancelled"):
            final = status in ("completed", "failed")
            result = dict(status=status if final else "needs_input", summary="summary")
            task = dict(task_id=self.task_id, status=status, needs_input_at=utc(),
                        completed_at=utc() if status != "needs_input" else None,
                        superseded_by_task_id="task-" + "2"*32 if status == "superseded" else None,
                        cancel_reason="done" if status == "cancelled" else None,
                        result=result if status != "needs_input" else None)
            _, output = self.invoke(["wait", self.task_id], task)
            self.assertEqual(output, result if final else task)


class TestInputActions(HttpCase):
    def api(self, db, path, data=None, expected=200):
        code, _, body = self._dispatch_http(
            db, "GET" if data is None else "POST", "/api/tasks" + path,
            [("Authorization", f"Bearer {TOKEN}")],
            json.dumps(data).encode() if data is not None else b"",
        )
        self.assertEqual(code, expected)
        return json.loads(body)

    def waiting(self, db, key="initial", **kwargs):
        task_id = new_task(db, key, **kwargs)
        db.report(dict(task_id=task_id, status="needs_input", summary="Which?", details="A or B"))
        return task_id

    def test_reply_metadata_delivery_and_replay(self):
        db = self.make_db()
        db.subscribe(make_subscription("sub_" + "1" * 32), 60_000)
        task_id = self.waiting(db, context={"item": 2}, reply_hint="hint")
        item, = self.api(db, "")["tasks"]
        self.assertTrue(item["needs_input_at"].endswith("Z"))
        self.assertEqual(item["result_summary"], "Which?")
        extra = {"needs_input_at", "result_summary", "parent_task_id",
                 "superseded_by_task_id", "cancel_reason"}
        pending, = db.pending_tasks(include_needs_input=True)["tasks"]
        self.assertEqual(set(pending), {"task_id", "source", "title", "status", "created_at",
                                       "read_at", "completed_at", "lease_until", "delivery_status"})
        self.assertEqual(set(item), set(pending) | extra)
        self.assertEqual(self.api(db, "/" + task_id), dict(item, delivery=db.detail(task_id)["delivery"],
                                                          result=db.detail(task_id)["result"]))
        with patch("bridge_mcp.db.utc", return_value="2031-01-01T00:00:00Z"):
            db.report(dict(task_id=task_id, status="needs_input", summary="Which now?", details="A or B"))
        self.assertEqual(db.detail(task_id)["needs_input_at"], item["needs_input_at"])
        path = f"/{task_id}/reply"
        payload = dict(idempotency_key="next", reply="Choose B")
        other = self.waiting(db, "occupied")
        for key in ("occupied", "initial"):
            self.assertEqual(self.api(db, path, dict(payload, idempotency_key=key), 409),
                             {"error": "conflict", "status": "needs_input"})
        created = self.api(db, path, payload, 201)
        child = created["superseded_by_task_id"]
        self.assertEqual(created, dict(task_id=task_id, status="superseded",
            superseded_by_task_id=child, followup_task=dict(task_id=child, status="queued",
                                                          delivery_status="pending")))
        self.assertEqual(db.detail(task_id)["superseded_by_task_id"], child)
        self.assertEqual(db.detail(child)["parent_task_id"], task_id)
        self.assertEqual(self.api(db, path, dict(payload, source="t3")), created)
        for changes in (dict(reply="A"), dict(source="manual"), dict(idempotency_key="new")):
            self.assertEqual(self.api(db, path, dict(payload, **changes), 409),
                             {"error": "conflict", "status": "superseded"})
        self.api(db, f"/{other}/reply", payload, 409)
        for action, body in (("reply", payload), ("cancel", {})):
            self.assertEqual(self.api(db, f"/{child}/{action}", body, 409)["status"], "queued")
        task = db.read_task(child)
        self.assertEqual(task["context"], {"item": 2})
        self.assertEqual(task["reply_hint"], "hint")
        self.assertEqual(task["title"], "Task initial")
        for part in ("Complete this task", "Which now?", "A or B", "Choose B"):
            self.assertIn(part, task["instructions"])
        self.assertEqual(self.api(db, path, payload)["followup_task"],
                         dict(task_id=child, status="acknowledged", delivery_status="cancelled"))
        self.assertEqual(len(db.tasks(10)), 3)

    def test_reply_context_budget_and_multiround_history(self):
        db = self.make_db(max_instructions=192)
        parent = self.waiting(db, instructions="目标" + "🌕" * 46)
        path = f"/{parent}/reply"
        before = db.detail(parent)
        for reply in ("答" * 50, "答" * 70):
            self.api(db, path, dict(idempotency_key="first", reply=reply), 400)
            self.assertEqual(db.detail(parent), before)
            self.assertEqual(len(db.tasks(10)), 1)

        first = self.api(db, path, dict(idempotency_key="first", reply="上轮回答"), 201)
        child = first["superseded_by_task_id"]
        db.report(dict(task_id=child, status="needs_input", summary="下一步？" * 30))
        second = self.api(db, f"/{child}/reply", dict(idempotency_key="second", reply="本轮回答"), 201)
        text = db.read_task(second["superseded_by_task_id"])["instructions"]
        self.assertLessEqual(len(text.encode()), 192)
        self.assertNotIn("�", text)
        for part in ("目标", "\n[truncated]\n", "上轮回答", "Previous question:", "下一"):
            self.assertIn(part, text)
        self.assertTrue(text.endswith("User reply:\n本轮回答"))

        db.report(dict(task_id=second["superseded_by_task_id"], status="needs_input", summary="第三问？" * 20))
        third = self.api(db, f"/{second['superseded_by_task_id']}/reply",
                         dict(idempotency_key="third", reply="第三轮答"), 201)
        third_text = db.read_task(third["superseded_by_task_id"])["instructions"]
        self.assertLessEqual(len(third_text.encode()), 192)
        self.assertNotIn("\ufffd", third_text)
        self.assertEqual(third_text.count("Original instructions:\n"), 1)
        self.assertTrue(third_text.startswith("Original instructions:\n目标"))
        self.assertIn("本轮回答", third_text)
        self.assertTrue(third_text.endswith("User reply:\n第三轮答"))

    def test_prune_preserves_replay_until_parent_removed(self):
        db = self.make_db(max_tasks=2)
        db.subscribe(make_subscription("sub_" + "3" * 32), 60_000)
        parent = new_task(db, "parent")
        event = db.claim()
        db.report(dict(task_id=parent, status="needs_input", summary="Which?"))
        path = f"/{parent}/reply"
        payload = dict(idempotency_key="next", reply="yes")
        child = self.api(db, path, payload, 201)["superseded_by_task_id"]
        db.report(dict(task_id=child, status="completed", summary="done"))
        with db.connect(True) as conn:
            self.assertFalse(db.prune(conn, 1))
        self.assertEqual(self.api(db, path, payload)["followup_task"], dict(
            task_id=child, status="completed", delivery_status="cancelled"
        ))
        db.finish(event, "received", 200)
        with db.connect(True) as conn:
            self.assertTrue(db.prune(conn, 0))
        self.assertEqual(db.tasks(10), [])

        # Shrinking max_tasks and hitting 503 on create must roll back partial pruning.
        db2 = self.make_db(max_tasks=2)
        t1 = new_task(db2, "keep-active")
        t2 = new_task(db2, "done-old")
        shrunk = self.make_db(max_tasks=1)
        shrunk.report(dict(task_id=t2, status="completed", summary="ok"))
        code, body = lan_api.create(shrunk, dict(
            source="t3", idempotency_key="third-over", title="T3", instructions="run"
        ))
        self.assertEqual((code, body), (503, {"error": "task capacity reached"}))
        self.assertEqual({r["task_id"] for r in shrunk.tasks(10)}, {t1, t2})

    def test_summary_preserves_embedded_nul(self):
        db = self.make_db()
        task_id = new_task(db, "nul")
        summary = "before\x00之后"
        db.report(dict(task_id=task_id, status="needs_input", summary=summary))
        item, = self.api(db, "")["tasks"]
        detail = self.api(db, "/" + task_id)
        self.assertEqual(detail["result"]["summary"], summary)
        for row in (item, detail):
            self.assertEqual(row["result_summary"], summary)
            self.assertNotIn("_result_json", row)
        self.assertNotIn("result", item)

    def test_concurrent_identical_replies_create_one_child(self):
        db = self.make_db()
        parent = self.waiting(db)
        start = threading.Barrier(6)

        def submit(_):
            start.wait(timeout=5)
            return lan_api.handle(db, "POST", f"/api/tasks/{parent}/reply",
                                  lambda: dict(idempotency_key="same", reply="yes", source="t3"))

        with ThreadPoolExecutor(max_workers=6) as pool:
            outcomes = list(pool.map(submit, range(6)))
        self.assertCountEqual([code for code, _ in outcomes], [201] + [200] * 5)
        children = {data["superseded_by_task_id"] for _, data in outcomes}
        self.assertEqual(children, {db.detail(parent)["superseded_by_task_id"]})
        self.assertEqual(len(db.tasks(10)), 2)

    def test_reply_cancel_race_has_one_winner(self):
        db = self.make_db()
        task_id = self.waiting(db)
        start = threading.Barrier(2)

        def resolve(action, body):
            start.wait(timeout=5)
            return lan_api.handle(db, "POST", f"/api/tasks/{task_id}/{action}", lambda: body)

        with ThreadPoolExecutor(max_workers=2) as pool:
            reply = pool.submit(resolve, "reply", dict(reply="yes", idempotency_key="new"))
            cancel = pool.submit(resolve, "cancel", {})
            outcomes = [reply.result(), cancel.result()]
        status = db.detail(task_id)["status"]
        self.assertIn((409, {"error": "conflict", "status": status}), outcomes)
        if status == "superseded":
            self.assertEqual(reply.result()[0], 201)
            self.assertEqual(len(db.tasks(10)), 2)
        else:
            self.assertEqual(status, "cancelled")
            self.assertEqual(cancel.result()[0], 200)
            self.assertEqual(len(db.tasks(10)), 1)

    def test_capacity_depth_and_utf8(self):
        db = self.make_db(max_tasks=1, max_instructions=128)
        task_id = self.waiting(db, instructions="猫" * 42)
        payload = dict(idempotency_key="next", reply="回答🌕")
        self.assertEqual(self.api(db, f"/{task_id}/reply", payload, 503),
                         {"error": "task capacity reached"})
        self.assertEqual(db.detail(task_id)["status"], "needs_input")
        db = self.make_db(max_tasks=2, max_instructions=128)
        for depth in range(10):
            payload["idempotency_key"] = str(depth)
            result = self.api(db, f"/{task_id}/reply", payload, 201)
            self.assertEqual(result["followup_task"]["delivery_status"], "no_subscription")
            task_id = result["superseded_by_task_id"]
            text = db.read_task(task_id)["instructions"]
            self.assertLessEqual(len(text.encode()), 128)
            self.assertNotIn("�", text)
            for part in ("回答🌕", "Which?", "[truncated]"):
                self.assertIn(part, text)
            db.report(dict(task_id=task_id, status="needs_input", summary="Which?", details="问" * 300))
        self.assertEqual(self.api(db, f"/{task_id}/reply", dict(payload, idempotency_key="limit"), 409),
                         {"error": "conflict", "status": "needs_input"})

    def test_cancel_and_validation(self):
        db = self.make_db()
        task_id = self.waiting(db)
        reply = dict(idempotency_key="next", reply="answer")
        for action, valid, invalid in (
            ("reply", reply, [{}, dict(reply="x"), dict(reply, reply=" "),
                              dict(reply, source="unknown"), dict(reply, reply="字" * 5462),
                              dict(reply, idempotency_key=" "), dict(reply, idempotency_key="x"*257)]),
            ("cancel", {}, [dict(reason=None), dict(reason="字"*342),
                            dict(idempotency_key=3), dict(idempotency_key="a"*257)]),
        ):
            self.api(db, "/task-" + "0"*32 + "/" + action, valid, 404)
            for data in invalid + [dict(valid, unknown=True), []]:
                self.api(db, f"/{task_id}/{action}", data, 400)
        path = f"/{task_id}/cancel"
        payload = dict(idempotency_key="stop", reason="  done  ")
        result = self.api(db, path, payload)
        self.assertTrue(result["completed_at"].endswith("Z"))
        self.assertEqual(result, dict(task_id=task_id, status="cancelled",
            completed_at=db.detail(task_id)["completed_at"], cancel_reason="  done  "))
        self.assertEqual(self.api(db, path, payload), result)
        for data in ({}, dict(payload, reason="other"), dict(payload, idempotency_key="other")):
            self.assertEqual(self.api(db, path, data, 409), {"error":"conflict", "status":"cancelled"})
        self.api(db, f"/{task_id}/reply", reply, 409)
        for key, data in (("empty", {}), ("blank", dict(reason=" ", idempotency_key=" "))):
            path = "/" + self.waiting(db, key) + "/cancel"
            self.assertIsNone(self.api(db, path, data)["cancel_reason"])
            self.api(db, path, data, 409)

    def test_finalized_tasks_reject_late_mcp_reports_and_prune(self):
        db = self.make_db()
        db.subscribe(make_subscription("sub_" + "2"*32), 60_000)
        for action, data, code, status in (
            ("reply", dict(idempotency_key="more", reply="yes"), 201, "superseded"),
            ("cancel", {}, 200, "cancelled"),
        ):
            task_id = new_task(db, action)
            token = db.read_task(task_id)["claim_token"]
            old = dict(task_id=task_id, status="needs_input", summary="Question")
            db.report(dict(old, claim_token=token))
            with db.connect(True) as conn:
                conn.execute("UPDATE outbox SET status='pending',next_at=? WHERE task_id=?", (utc(), task_id))
            self.api(db, f"/{task_id}/{action}", data, code)
            before = db.detail(task_id)
            self.assertEqual(before["status"], status)
            self.assertTrue(before["completed_at"].endswith("Z"))
            self.assertEqual(before["result"], old)
            self.assertEqual(before["delivery_status"], "cancelled")
            self.assertIsNone(before["delivery"]["next_at"])
            with db.connect() as conn:
                self.assertEqual(tuple(conn.execute(
                    "SELECT claim_token,lease_until FROM tasks WHERE task_id=?", (task_id,)
                ).fetchone()), (None, None))
            for report in ("needs_input", "completed", "failed"):
                for extra in ({}, {"claim_token": token}):
                    args = dict(old, status=report, **extra)
                    with self.assertRaisesRegex(ValueError, "Result already finalized"):
                        db.report(args)
                    req = dict(jsonrpc="2.0", id=1, method="tools/call",
                               params=dict(name="report_task_result", arguments=args))
                    with self.assertLogs(mcp_handler.LOG, level="WARNING"):
                        _, headers, body = self._dispatch_http(
                            db, "POST", "/mcp", body=json.dumps(req).encode(), mcp=True)
                    self.assertEqual(json.loads(body)["error"]["code"], -32602)
                    self.assertNotIn("Access-Control-Allow-Origin", headers)
            self.assertEqual(db.detail(task_id), before)
        with db.connect(True) as conn:
            self.assertTrue(db.prune(conn, 1))
            self.assertEqual(conn.execute("SELECT count(*) FROM task_results").fetchone()[0], 0)
        self.assertEqual([r["status"] for r in db.tasks(10)], ["queued"])

    def test_action_cors_and_auth(self):
        db = self.make_db()
        for action in ("reply", "cancel"):
            for i, origin in enumerate((None, "http://localhost:3000")):
                key = action + str(i)
                task_id = self.waiting(db, key)
                path = f"/api/tasks/{task_id}/{action}"
                body = json.dumps(dict(reply="ok", idempotency_key=key+"-child")
                                  if action == "reply" else {}).encode()
                auth = [("Authorization", f"Bearer {TOKEN}")]
                self.assertEqual(self._dispatch_http(db, "POST", path, body=body)[0], 401)
                for method in ("OPTIONS", "POST"):
                    bad = [("Origin", "https://evil.example")]
                    code, headers, _ = self._dispatch_http(db, method, path, auth + bad, body)
                    self.assertEqual(code, 403)
                    self.assertNotIn("Access-Control-Allow-Origin", headers)
                    allowed = [("Origin", origin)] if origin else []
                    code, headers, _ = self._dispatch_http(
                        db, method, path, allowed + (auth if method == "POST" else []), body)
                    self.assertEqual(code, 204 if method == "OPTIONS" else 201 if action == "reply" else 200)
                    self.assertEqual(headers["Access-Control-Allow-Origin"], origin or "t3code://app")


class TestLanCors(HttpCase):
    def test_lan_api_cors_allowlist_preflight_and_get(self):
        db = self.make_db()
        for origin in (
            "t3code://app",
            "http://127.0.0.1:5733",
            "http://localhost:3000",
            "https://localhost",
        ):
            with self.subTest(origin=origin):
                code, hdrs, raw = self._dispatch_http(
                    db, "OPTIONS", "/api/tasks?limit=10", [("Origin", origin)]
                )
                self.assertEqual(code, 204)
                self.assertNotIn("Content-Length", hdrs)
                self.assertEqual(raw, b"")
                self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), origin)
                self.assertEqual(hdrs.get("Vary"), "Origin")
                self.assertEqual(
                    hdrs.get("Access-Control-Allow-Methods"), "GET, POST, OPTIONS"
                )
                self.assertEqual(
                    hdrs.get("Access-Control-Allow-Headers"),
                    "Authorization, Content-Type",
                )
                self.assertEqual(hdrs.get("Access-Control-Max-Age"), "600")

        code, hdrs, raw = self._dispatch_http(
            db,
            "GET",
            "/api/status",
            [("Origin", "t3code://app"), ("Authorization", f"Bearer {TOKEN}")],
        )
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "t3code://app")
        self.assertEqual(json.loads(raw.decode())["version"], "0.1.0")

        code, hdrs, _ = self._dispatch_http(
            db, "GET", "/api/status", [("Origin", "t3code://app")]
        )
        self.assertEqual(code, 401)
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "t3code://app")

        # Packaged T3 Desktop strips Origin on outbound http://*/* requests.
        code, hdrs, raw = self._dispatch_http(db, "OPTIONS", "/api/status", [])
        self.assertEqual(code, 204)
        self.assertEqual(raw, b"")
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "t3code://app")
        self.assertEqual(hdrs.get("Vary"), "Origin")
        self.assertEqual(
            hdrs.get("Access-Control-Allow-Methods"), "GET, POST, OPTIONS"
        )
        self.assertEqual(
            hdrs.get("Access-Control-Allow-Headers"), "Authorization, Content-Type"
        )
        self.assertEqual(hdrs.get("Access-Control-Max-Age"), "600")

        code, hdrs, raw = self._dispatch_http(
            db, "GET", "/api/status", [("Authorization", f"Bearer {TOKEN}")]
        )
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "t3code://app")
        self.assertEqual(json.loads(raw.decode())["version"], "0.1.0")

        code, hdrs, _ = self._dispatch_http(db, "GET", "/api/status", [])
        self.assertEqual(code, 401)
        self.assertEqual(hdrs.get("Access-Control-Allow-Origin"), "t3code://app")

    def test_lan_api_cors_rejects_disallowed_origins_and_env_config(self):
        db = self.make_db(cors_origins=frozenset({"https://dashboard.example:8443"}))
        for bad_headers in (
            [("Origin", "null")],
            [("Origin", "https://evil.example")],
            [("Origin", "http://127.0.0.1.evil.example")],
            [("Origin", "t3code://app/extra")],
            [("Origin", "*")],
            [("Origin", "t3code://app"), ("Origin", "t3code://app")],
        ):
            with self.subTest(headers=bad_headers):
                code, hdrs, _ = self._dispatch_http(
                    db, "OPTIONS", "/api/status", bad_headers
                )
                self.assertEqual(code, 403)
                self.assertNotIn("Access-Control-Allow-Origin", hdrs)

                code, hdrs, _ = self._dispatch_http(
                    db,
                    "GET",
                    "/api/status",
                    bad_headers + [("Authorization", f"Bearer {TOKEN}")],
                )
                self.assertEqual(code, 200)
                self.assertNotIn("Access-Control-Allow-Origin", hdrs)

        code, hdrs, _ = self._dispatch_http(
            db, "OPTIONS", "/api/status", [("Origin", "https://dashboard.example:8443")]
        )
        self.assertEqual(code, 204)
        self.assertEqual(
            hdrs.get("Access-Control-Allow-Origin"), "https://dashboard.example:8443"
        )

        for hdr_list in ([("Origin", "t3code://app")], []):
            code, hdrs, _ = self._dispatch_http(db, "OPTIONS", "/healthz", hdr_list)
            self.assertEqual(code, 404)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)

            code, hdrs, _ = self._dispatch_http(db, "GET", "/healthz", hdr_list)
            self.assertEqual(code, 200)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)

        env = {"BRIDGE_DISPATCH_TOKEN": TOKEN, "BRIDGE_CORS_ORIGINS": "*"}
        with patch.dict("os.environ", env, clear=True), self.assertRaises(ValueError):
            Config.load()
        env["BRIDGE_CORS_ORIGINS"] = "https://bad.example/path"
        with patch.dict("os.environ", env, clear=True), self.assertRaises(ValueError):
            Config.load()
        env["BRIDGE_CORS_ORIGINS"] = "https://dashboard.example:8443"
        with patch.dict("os.environ", env, clear=True):
            loaded = Config.load()
        self.assertEqual(loaded.cors_origins, frozenset({"https://dashboard.example:8443"}))

    def test_default_ports_in_config_match_browser_origins(self):
        env = {
            "BRIDGE_DISPATCH_TOKEN": TOKEN,
            "BRIDGE_CORS_ORIGINS": "https://dashboard.example:443,http://dashboard.example:80",
        }
        with patch.dict("os.environ", env, clear=True):
            config = Config.load()
        for origin in ("https://dashboard.example", "http://dashboard.example"):
            self.assertTrue(config.allows_cors_origin(origin))
            self.assertFalse(config.allows_cors_origin(origin + ":8443"))

    def test_malformed_target_returns_bad_request_without_cors(self):
        code, headers, raw = self._dispatch_http(
            self.make_db(), "GET", "http://[invalid/api/tasks", [("Origin", "t3code://app")]
        )
        self.assertEqual(code, 400)
        self.assertEqual(json.loads(raw), {"error": "invalid request"})
        self.assertFalse(any(key.startswith("Access-Control-") for key in headers))
        self.assertNotIn("Vary", headers)

    def test_mcp_port_never_emits_cors_headers(self):
        db = self.make_db()
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()
        for hdr_list in ([("Origin", "t3code://app")], []):
            code, hdrs, _ = self._dispatch_http(
                db, "OPTIONS", "/mcp", hdr_list, mcp=True
            )
            self.assertEqual(code, 405)
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)

            code, hdrs, raw = self._dispatch_http(
                db, "POST", "/mcp", hdr_list, body=ping, mcp=True
            )
            self.assertEqual(code, 200)
            self.assertEqual(json.loads(raw.decode())["result"], {})
            self.assertNotIn("Access-Control-Allow-Origin", hdrs)


if __name__ == "__main__":
    unittest.main()
