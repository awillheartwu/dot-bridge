import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path


def number(name, default, maximum=2**31 - 1, minimum=1):
    value = int(os.getenv(name, str(default)))
    if not minimum <= value <= maximum:
        raise ValueError(name)
    return value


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
                re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part)
                for part in host.split(".")
            ):
                raise ValueError("ALLOWED_CALLBACK_HOSTS")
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
        )
