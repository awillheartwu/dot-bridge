# dot-bridge

A lightweight, self-hosted bidirectional **MCP Events** bridge connecting local coding agents (such as T3 Code, Codex, Antigravity, or Claude Code) with **ChatGPT / OpenAI Dots** over **OpenAI Secure MCP Tunnel**.

Zero third-party Python runtime dependencies — built purely on Python 3.12+ standard library + SQLite WAL + official `ghcr.io/openai/tunnel-client`.

## Why

- **Cloud → Local**: ChatGPT / Dot connects privately through OpenAI Secure MCP Tunnel (outbound HTTPS only, no public inbound ports) to drain queued tasks with exclusive leases (`claim_token`) and report structured results back.
- **Local → Cloud (Event-Driven Wake-up)**: Local agents on your workstation submit tasks over LAN; the bridge signs and delivers an OpenAI **MCP Events** webhook (`Standard Webhooks`, HMAC-SHA256) to `connectors.api.openai.com` (HTTP 2xx confirms delivery to OpenAI's receiver) so Dot wakes up without email or polling and drains the FIFO backlog.
- **24/7 Hybrid Friendly**: Run the tiny bridge + `tunnel-client` on an always-on Linux host/NAS while your laptop sleeps, and collect completed results whenever you return.

## Architecture

```text
Workstation (Mac / Linux / Windows)
  ├─ Local Agents (T3 Code / Codex / Antigravity)
  └─ cli/dot_bridge.py (LAN HTTP + Bearer token)
         │
         ▼
Always-on Host / NAS (Docker Compose)
  ├─ bridge-mcp (Python 3.12 stdlib + SQLite WAL, non-root, read-only rootfs)
  │    ├─ MCP Streamable HTTP (/mcp): server/discover, initialize, tools, events/*
  │    ├─ LAN Dispatch API (/api/*, /healthz, /readyz): create, query, reply/cancel needs_input
  │    └─ Signed Webhook Sender ──(HMAC-SHA256)──▶ connectors.api.openai.com
  │                                                      │
  └─ tunnel-client (ghcr.io/openai/tunnel-client)        ▼
       └──(Outbound HTTPS)──▶ OpenAI Tunnel ◀──▶ ChatGPT / Dot
```

## Quick Start

1. **Create an OpenAI Secure MCP Tunnel** in OpenAI Platform (`Settings → Organization → Tunnels`) and generate a restricted runtime API key with **Tunnels Read + Use** permissions only (do not grant `Manage` to runtime keys).
2. **Prepare runtime `.env`** on your Linux host / NAS (never commit `.env`):
   ```bash
   cp .env.example .env
   chmod 600 .env
   # Fill OPENAI_TUNNEL_ID, OPENAI_TUNNEL_API_KEY, and a 64-hex BRIDGE_DISPATCH_TOKEN (openssl rand -hex 32)
   docker compose --env-file .env up -d --build
   ```
3. **Bind the Tunnel in ChatGPT Web**: enable **Developer Mode** → **Plugins / Apps** → Add custom MCP → **Connection: Tunnel** → select your Tunnel ID → configure tool permissions (allow `report_task_result` for unattended replies) → ask your Dot to subscribe to `task.dispatched` (`queue_id: "default"`). See [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) for the exact prompt.
4. **Verify end-to-end from your workstation**:
   ```bash
   export DOT_BRIDGE_URL="http://<HOST_LAN_IP>:8766"
   export DOT_BRIDGE_TOKEN="<64-hex-token>"

   python3 cli/dot_bridge.py status
   python3 cli/dot_bridge.py send --title "Smoke test" --instructions "Read this task and reply via report_task_result."
   python3 cli/dot_bridge.py wait <returned_task_id>
   # If Dot requests clarification (needs_input), reply to spawn a follow-up or cancel:
   python3 cli/dot_bridge.py reply <task_id> --reply "Proceed with option B."
   python3 cli/dot_bridge.py cancel <task_id> --reason "No longer needed"
   ```
5. **Run unit tests locally** (Python 3.12+):
   ```bash
   python3.12 -m unittest discover -s tests -v
   ```

## Status & Docs

**Active (`v0.1.0`)** — end-to-end verified on NAS Docker Compose + live ChatGPT Dot MCP Events wake-up and structured result return.

- [Project Profile](docs/project-profile.md)
- [Implementation Plan](docs/PLAN.md)
- [MCP Events & Bidirectional API Spec](docs/MCP_EVENTS_SPEC.md)
- [Deployment, Secrets & Operations Guide](docs/DEPLOYMENT.md)

## Security & Privacy Guarantees

- **Zero secrets in Git**: All runtime credentials (`OPENAI_TUNNEL_ID`, `OPENAI_TUNNEL_API_KEY`, `BRIDGE_DISPATCH_TOKEN`) live outside Git in `.env` or CI secrets.
- **Strict callback host allowlist**: Outbound webhook delivery only permits explicitly approved HTTPS hosts (default: `connectors.api.openai.com`), blocks redirects and private/reserved IPs by default, and pins TLS SNI to the validated host.
- **Strict LAN CORS allowlist**: LAN `/api/*` permits only explicitly trusted local origins (`t3code://app`, `localhost`/`127.0.0.1`, and optional `BRIDGE_CORS_ORIGINS`), never emits `*`, rejects disallowed origins on `OPTIONS` and `reply`/`cancel` writes, and keeps `/mcp`, `/healthz`, and `/readyz` free of CORS headers.
- **No arbitrary shell execution**: The bridge stores bounded task payloads and structured results only; it never exposes arbitrary command execution or unrestricted filesystem access.
- **Event payload minimization**: Webhook events carry only `queue_id`, `task_id`, `kind`, and self-reported `source` metadata (never verified identity or raw instructions); Dot retrieves full task details over the authenticated MCP tool channel.

## License

[MIT](LICENSE)
