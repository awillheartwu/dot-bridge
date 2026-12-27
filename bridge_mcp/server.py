import json
import logging
import os
import signal
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import lan_api, mcp_handler, webhook
from .config import Config
from .db import Database


class Server(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, port, db, worker, mcp=False):
        self.db, self.worker, self.mcp = db, worker, mcp
        super().__init__(("", port), Handler)

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(15)
        return sock, addr

    def handle_error(self, *args):
        logging.getLogger(__name__).error("Request failed")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Never log URLs, headers or request lines.
        pass

    def send_error(self, code, *args):
        self.respond(code, {"error": "HTTP error"})

    def respond(self, code, data):
        body = json.dumps(data, allow_nan=False).encode() if data is not None else b""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def read_json(self):
        if (
            len(self.headers.get_all("Content-Length", [])) != 1
            or "Transfer-Encoding" in self.headers
        ):
            raise ValueError
        length = int(self.headers["Content-Length"])
        if (
            not 0
            < length
            <= max(1024 * 1024, 6 * self.server.db.config.max_instructions + 65536)
        ):
            raise OverflowError
        raw = self.rfile.read(length)
        if len(raw) != length:
            raise ValueError
        data = json.loads(raw.decode())
        json.dumps(data, allow_nan=False, ensure_ascii=False).encode()
        return data

    def route(self):
        db = self.server.db
        if self.server.mcp:
            if self.path != "/mcp":
                return 404, {}
            if self.command != "POST":
                return 405, {}
            try:
                request = self.read_json()
            except (ValueError, RecursionError):
                return mcp_handler.error(-32700, "Parse error")
            try:
                return mcp_handler.handle(db, request)
            except sqlite3.Error:
                return mcp_handler.error(
                    -32603, "Storage unavailable", request.get("id")
                )
        if self.command == "GET":
            if self.path == "/healthz":
                return 200, {"ok": True}
            if self.path == "/readyz":
                ok = self.server.worker.is_alive() and bool(db.config.hosts)
                return (200 if ok else 503), dict(ok=ok, **db.stats(ready=True))
        if not self.path.startswith("/api/"):
            return 404, {}
        if not lan_api.authorized(self.headers, db.config):
            return 401, {"error": "unauthorized"}
        return lan_api.handle(db, self.command, self.path, self.read_json)

    def process(self):
        try:
            self.respond(*self.route())
        except OverflowError:
            self.respond(413, {"error": "request too large"})
        except (ValueError, RecursionError):
            self.respond(400, {"error": "invalid request"})
        except KeyError:
            self.respond(404, {"error": "not found"})
        except sqlite3.Error:
            self.respond(503, {"ok": False})

    do_POST = do_GET = process


def main():
    os.umask(0o077)
    try:
        config = Config.load()
    except ValueError:
        raise SystemExit("Invalid bridge configuration") from None
    logging.basicConfig(level=config.log_level)
    db = Database(config)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    worker = threading.Thread(target=webhook.worker, args=(db, stop), daemon=True)
    with (
        Server(config.mcp_port, db, worker, True) as mcp,
        Server(config.lan_port, db, worker) as lan,
    ):
        worker.start()
        for server in (mcp, lan):
            threading.Thread(target=server.serve_forever, daemon=True).start()
        logging.getLogger(__name__).info("Bridge ready")
        stop.wait()
        mcp.shutdown()
        lan.shutdown()
        worker.join(timeout=webhook.TIMEOUT + 1)
