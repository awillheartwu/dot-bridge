import ipaddress
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_LOCAL_ORIGIN_RE = re.compile(
    r"^https?://(127\.0\.0\.1|localhost)(?::[1-9][0-9]{0,4})?$"
)
HOST_LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SCHEME_RE = re.compile(r"[a-z][a-z0-9+.-]*")


def number(name, default, maximum=2**31 - 1, minimum=1):
    value = int(os.getenv(name, str(default)))
    if not minimum <= value <= maximum:
        raise ValueError(name)
    return value


def validate_origin(value):
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 256
        or not value.isascii()
        or not value.isprintable()
        or "*" in value
        or any(c.isspace() for c in value)
    ):
        raise ValueError("BRIDGE_CORS_ORIGINS")
    parts = urlsplit(value)
    scheme = parts.scheme.lower()
    host = parts.hostname
    if (
        not SCHEME_RE.fullmatch(scheme)
        or not host
        or parts.username is not None
        or parts.password is not None
        or parts.path
        or parts.query
        or parts.fragment
    ):
        raise ValueError("BRIDGE_CORS_ORIGINS")
    if len(host) > 253:
        raise ValueError("BRIDGE_CORS_ORIGINS")
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        if not all(HOST_LABEL_RE.fullmatch(part) for part in host.split(".")):
            raise ValueError("BRIDGE_CORS_ORIGINS") from None
    try:
        port = parts.port
    except ValueError:
        raise ValueError("BRIDGE_CORS_ORIGINS") from None
    if port is not None:
        if not 1 <= port <= 65535 or parts.netloc.lower() != f"{host}:{port}":
            raise ValueError("BRIDGE_CORS_ORIGINS")
        if (scheme, port) in (("http", 80), ("https", 443)):
            return f"{scheme}://{host}"
        return f"{scheme}://{host}:{port}"
    if parts.netloc.lower() != host:
        raise ValueError("BRIDGE_CORS_ORIGINS")
    return f"{scheme}://{host}"


@dataclass(frozen=True)
class Config:
    token: str = field(repr=False)
    data_dir: Path
    mcp_port: int
    lan_port: int
    hosts: frozenset[str]
    allow_private: bool
    ttl: int
    max_tasks: int
    max_instructions: int
    log_level: str
    task_lease_seconds: int = 900
    cors_origins: frozenset[str] = frozenset()

    def allows_cors_origin(self, origin):
        try:
            canonical = validate_origin(origin)
        except ValueError:
            return False
        if origin != canonical:
            return False
        return (
            origin == "t3code://app"
            or bool(DEFAULT_LOCAL_ORIGIN_RE.fullmatch(origin))
            or origin in self.cors_origins
        )

    @classmethod
    def load(cls):
        token = os.getenv("BRIDGE_DISPATCH_TOKEN", "")
        if not re.fullmatch(r"[a-fA-F0-9]{64}", token):
            raise ValueError("BRIDGE_DISPATCH_TOKEN must be 64 hex characters")
        mcp = number("MCP_PORT", 8765, 65535)
        lan = number("LAN_API_PORT", 8766, 65535)
        if lan == mcp:
            raise ValueError("Ports must differ")
        hosts = frozenset(
            h.strip().lower()
            for h in os.getenv(
                "ALLOWED_CALLBACK_HOSTS", "connectors.api.openai.com"
            ).split(",")
        )
        for host in hosts:
            if len(host) > 253 or not all(
                HOST_LABEL_RE.fullmatch(part) for part in host.split(".")
            ):
                raise ValueError("ALLOWED_CALLBACK_HOSTS")
        raw_cors = os.getenv("BRIDGE_CORS_ORIGINS", "").strip()
        cors_origins = (
            frozenset(validate_origin(item.strip()) for item in raw_cors.split(","))
            if raw_cors
            else frozenset()
        )
        private = os.getenv("ALLOW_PRIVATE_CALLBACK_IPS", "false").lower()
        if private not in ("true", "false"):
            raise ValueError("ALLOW_PRIVATE_CALLBACK_IPS")
        level = os.getenv("LOG_LEVEL", "INFO").upper()
        if level not in logging.getLevelNamesMapping():
            raise ValueError("LOG_LEVEL")
        return cls(
            token,
            Path(os.getenv("BRIDGE_DATA_DIR", "/data")),
            mcp,
            lan,
            hosts,
            private == "true",
            number("SUBSCRIPTION_MAX_TTL_SECONDS", 86400),
            number("MAX_TASKS_STORED", 2000),
            number("MAX_INSTRUCTIONS_BYTES", 65536),
            level,
            number("TASK_LEASE_SECONDS", 900, maximum=86400, minimum=30),
            cors_origins,
        )
