import hmac
import http.client
import ipaddress
import json
import logging
import math
import queue
import secrets
import socket
import sqlite3
import ssl
import threading
import time
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from . import signing
from .db import utc

TIMEOUT = 12
RETRY_DELAYS = (5, 15, 45, 120)
_slots = threading.BoundedSemaphore(8)


class VerificationError(Exception):
    pass


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("Callback timed out")
    return left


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


def connect(host, config, deadline, active_sockets=None):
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
        remaining = _remaining(deadline)
        sock = socket.socket(family, kind, proto)
        if active_sockets is not None:
            active_sockets.append(sock)
        sock.settimeout(remaining)
        try:
            sock.connect(addr)
            sock.settimeout(_remaining(deadline))
            wrapped = context.wrap_socket(sock, server_hostname=host)
            if active_sockets is not None:
                active_sockets.append(wrapped)
            return wrapped
        except OSError:
            try:
                sock.close()
            except OSError:
                pass
            continue
    raise OSError("Callback unavailable")


def retry_after_seconds(value):
    if not value:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal():
        digits = value.lstrip("0") or "0"
        seconds = 300 if len(digits) > 3 else int(digits)
    else:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = math.ceil((date - datetime.now(UTC)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return None
    return max(1, min(300, seconds))


def post(
    config, sub, message_id, payload, verify=False, deadline=None, active_sockets=None
):
    deadline = time.monotonic() + TIMEOUT if deadline is None else deadline
    host, target = callback(sub["url"], config)
    body = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    conn = http.client.HTTPSConnection(host, timeout=_remaining(deadline))
    try:
        sock = connect(host, config, deadline, active_sockets)
        conn.sock = sock
        sock.settimeout(_remaining(deadline))
        conn.request(
            "POST", target, body, signing.headers(sub, message_id, body, utc())
        )
        sock.settimeout(_remaining(deadline))
        with conn.getresponse() as response:
            if verify and 200 <= response.status < 300:
                if sock.fileno() != -1:
                    sock.settimeout(_remaining(deadline))
                data = json.loads(response.read(8193))
                answer = data.get("challenge") if isinstance(data, dict) else None
                if not isinstance(answer, str) or not hmac.compare_digest(
                    answer.encode(), payload["challenge"].encode()
                ):
                    raise ValueError
            return response.status, retry_after_seconds(
                response.getheader("Retry-After")
            )
    finally:
        conn.close()


def _post_bounded(config, sub, message_id, payload, verify=False, on_done=None):
    deadline = time.monotonic() + TIMEOUT
    active_sockets = []
    result = queue.Queue(maxsize=1)

    def run():
        try:
            outcome = post(
                config,
                sub,
                message_id,
                payload,
                verify=verify,
                deadline=deadline,
                active_sockets=active_sockets,
            )
            result.put(("ok", outcome))
        except Exception as exc:
            result.put(("err", exc))
        finally:
            if on_done is not None:
                on_done()

    threading.Thread(target=run, daemon=True).start()
    try:
        kind, value = result.get(timeout=TIMEOUT)
    except queue.Empty:
        for sock in list(active_sockets):
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        raise TimeoutError("Callback timed out") from None
    if kind == "err":
        raise value
    return value


def verify(config, sub):
    # Bound total wall time including DNS and slow responses, not just each recv.
    if not _slots.acquire(False):
        raise VerificationError
    nonce = secrets.token_hex(32)
    try:
        code, _ = _post_bounded(
            config,
            sub,
            "verify_" + nonce,
            {"type": "verification", "challenge": nonce},
            verify=True,
            on_done=_slots.release,
        )
        if not 200 <= code < 300:
            raise VerificationError
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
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
        code, retry_after = _post_bounded(db.config, event, event["event_id"], payload)
    except ValueError:
        return "blocked", None, None
    except (OSError, http.client.HTTPException):
        code = retry_after = None
    if code is None or code in (408, 429) or 500 <= code < 600:
        retries = event["attempts"]
        if retries < len(RETRY_DELAYS):
            delay = max(RETRY_DELAYS[retries], retry_after or 0)
            return "pending", code, min(delay, 300)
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
