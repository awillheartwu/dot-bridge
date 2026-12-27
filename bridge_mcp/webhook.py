import hmac
import http.client
import ipaddress
import json
import logging
import queue
import secrets
import socket
import sqlite3
import ssl
import threading
from urllib.parse import urlsplit

from . import signing
from .db import utc

TIMEOUT = 12
_slots = threading.BoundedSemaphore(8)


class VerificationError(Exception):
    pass


def callback(url, config):
    if (
        not isinstance(url, str)
        or len(url) > 8192
        or not url.startswith("https://")
        or not url.isascii()
        or not url.isprintable()
        or any(c in url for c in " #\\")
    ):
        raise ValueError
    parts = urlsplit(url)
    host = parts.hostname
    if host not in config.hosts or parts.netloc.lower() not in (host, host + ":443"):
        raise ValueError
    return host, (parts.path or "/") + ("?" + parts.query if parts.query else "")


def connect(host, config):
    # Connect the validated sockaddr directly. Keep the original TLS SNI and Host.
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    for *_, addr in addresses:
        ip = ipaddress.ip_address(addr[0])
        if not config.allow_private and (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_loopback
            or ip.is_link_local
            or getattr(ip, "ipv4_mapped", None)
        ):
            raise ValueError
    context = ssl.create_default_context()
    for family, kind, proto, _, addr in addresses:
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(TIMEOUT)
            try:
                sock.connect(addr)
            except OSError:
                continue
            return context.wrap_socket(sock, server_hostname=host)
    raise OSError("Callback unavailable")


def post(config, sub, message_id, payload, verify=False):
    host, target = callback(sub["url"], config)
    body = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    conn = http.client.HTTPSConnection(host, timeout=TIMEOUT)
    try:
        conn.sock = connect(host, config)
        conn.request(
            "POST", target, body, signing.headers(sub, message_id, body, utc())
        )
        with conn.getresponse() as response:
            if verify and 200 <= response.status < 300:
                data = json.loads(response.read(8193))
                answer = data.get("challenge") if isinstance(data, dict) else None
                if not isinstance(answer, str) or not hmac.compare_digest(
                    answer.encode(), payload["challenge"].encode()
                ):
                    raise ValueError
            return response.status
    finally:
        conn.close()


def verify(config, sub):
    # Bound total wall time including DNS and slow responses, not just each recv.
    if not _slots.acquire(False):
        raise VerificationError
    result = queue.Queue()
    nonce = secrets.token_hex(32)

    def check():
        try:
            code = post(
                config,
                sub,
                "verify_" + nonce,
                {"type": "verification", "challenge": nonce},
                True,
            )
            result.put(200 <= code < 300)
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            result.put(False)
        finally:
            _slots.release()

    threading.Thread(target=check, daemon=True).start()
    try:
        if not result.get(timeout=TIMEOUT):
            raise VerificationError
    except queue.Empty:
        raise VerificationError from None


def deliver(db, event):
    payload = {
        "eventId": event["event_id"],
        "name": "task.dispatched",
        "timestamp": event["created_at"],
        "cursor": None,
        "data": {
            "queue_id": event["queue_id"],
            "task_id": event["task_id"],
            "kind": "task_dispatch",
            "source": event["source"],
        },
    }
    try:
        code = post(db.config, event, event["event_id"], payload)
    except ValueError:
        return "blocked", None, None
    except (OSError, http.client.HTTPException):
        code = None
    if code is None or code in (408, 429) or 500 <= code < 600:
        retries = event["attempts"]
        if retries < 3:
            return "pending", code, 2 ** (retries + 1)
        status = "exhausted"
    elif 200 <= code < 300:
        status = "received"
    elif 300 <= code < 400:
        status = "blocked"
    else:
        status = "rejected"
    return status, code, None


def worker(db, stop):
    while not stop.is_set():
        try:
            event = db.claim()
        except sqlite3.Error:
            logging.getLogger(__name__).error("Outbox unavailable")
            stop.wait(1)
            continue
        if event:
            outcome = deliver(db, event)
            # Retry a failed SQLite commit without posting the webhook again.
            while True:
                try:
                    db.finish(event, *outcome)
                    break
                except sqlite3.Error:
                    logging.getLogger(__name__).error("Cannot save delivery status")
                    if stop.wait(1):
                        return
        else:
            stop.wait(0.3)
