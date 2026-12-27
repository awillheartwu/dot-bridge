#!/usr/bin/env python3
"""Workstation client for the Dot Bridge LAN API."""

import argparse
import http.client
import json
import os
import re
import secrets
import sys
import time
from urllib.parse import urlencode, urlsplit


def request(url, token, path, data=None, timeout=15):
    cls = (
        http.client.HTTPSConnection
        if url.scheme == "https"
        else http.client.HTTPConnection
    )
    conn = cls(url.hostname, url.port, timeout=timeout)
    try:
        conn.request(
            "GET" if data is None else "POST",
            "/api/" + path,
            None if data is None else json.dumps(data, ensure_ascii=False).encode(),
            {"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                raise SystemExit(f"Bridge HTTP {response.status}")
            return json.load(response)
    finally:
        conn.close()


def run(args, token):
    url = urlsplit(os.environ["DOT_BRIDGE_URL"])
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.path not in ("", "/")
        or url.query
        or url.fragment
        or not token
    ):
        raise ValueError
    if args.command == "send":
        data = {
            "source": args.source,
            "title": args.title,
            "instructions": sys.stdin.read() if args.stdin else args.instructions,
            "context": json.loads(args.context),
            "reply_hint": args.reply_hint,
            "idempotency_key": args.idempotency_key or secrets.token_hex(16),
        }
        return request(url, token, "tasks", data)
    if args.command == "list":
        params = {"limit": args.limit, "offset": args.offset}
        if args.status:
            params["status"] = args.status
        return request(url, token, "tasks?" + urlencode(params))
    if args.command == "status" and not args.task_id:
        return request(url, token, "status")
    if not re.fullmatch(r"task-[a-f0-9]{32}", args.task_id):
        raise ValueError
    path = "tasks/" + args.task_id
    if args.command != "wait":
        task = request(url, token, path)
        return task["result"] if args.command == "result" else task
    if args.timeout <= 0 or args.interval <= 0:
        raise ValueError
    deadline = time.monotonic() + args.timeout
    while (remaining := deadline - time.monotonic()) > 0:
        task = request(url, token, path, timeout=min(15, remaining))
        if task["result"] is not None:
            return task["result"]
        time.sleep(min(args.interval, max(0, deadline - time.monotonic())))
    raise SystemExit("Timed out waiting for task")


def main():
    parser = argparse.ArgumentParser(prog="dot-bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send")
    send.add_argument("--title", required=True)
    send.add_argument("--source", default="manual")
    send.add_argument("--context", default="{}", help="JSON object")
    send.add_argument("--reply-hint", default="")
    send.add_argument("--idempotency-key")
    text = send.add_mutually_exclusive_group(required=True)
    text.add_argument("--stdin", action="store_true")
    text.add_argument("--instructions")
    commands.add_parser("status").add_argument("task_id", nargs="?")
    commands.add_parser("result").add_argument("task_id")
    listing = commands.add_parser("list")
    listing.add_argument("--limit", type=int, default=20)
    listing.add_argument("--offset", type=int, default=0)
    listing.add_argument("--status")
    wait = commands.add_parser("wait")
    wait.add_argument("task_id")
    wait.add_argument("--timeout", type=int, default=300)
    wait.add_argument("--interval", type=float, default=2)
    args = parser.parse_args()
    try:
        token = os.environ["DOT_BRIDGE_TOKEN"]
        result = run(args, token)
        print(
            json.dumps(result, ensure_ascii=False, indent=2).replace(
                token, "[redacted]"
            )
        )
    except (
        KeyError,
        ValueError,
        OSError,
        http.client.HTTPException,
        OverflowError,
        RecursionError,
    ):
        raise SystemExit(
            "Check DOT_BRIDGE_URL, DOT_BRIDGE_TOKEN, arguments and bridge connectivity"
        ) from None


if __name__ == "__main__":
    main()
