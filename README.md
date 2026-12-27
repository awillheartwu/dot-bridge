# dot-bridge

A lightweight, self-hosted bidirectional **MCP Events** bridge connecting local coding agents (such as T3 Code, Codex, Antigravity, or Claude Code) with **ChatGPT / OpenAI Dots** over **OpenAI Secure MCP Tunnel**.

## Why

- **Cloud → Local**: ChatGPT / Dot connects privately through OpenAI Secure MCP Tunnel (outbound HTTPS only, no public inbound ports) to fetch task details and report structured results back.
- **Local → Cloud (Proactive Wake-up)**: Local agents on your workstation send a task to the bridge over LAN; the bridge signs and pushes an OpenAI **MCP Events** webhook (`Standard Webhooks`, HMAC-SHA256) to wake Dot immediately—without relying on email or Slack polling.
- **24/7 Hybrid Friendly**: Run the tiny bridge + official `ghcr.io/openai/tunnel-client` on an always-on Linux host/NAS while your laptop sleeps, and pair with T3 Code's built-in MCP when your workstation is awake.

## Architecture

```text
Workstation (Mac / Linux / Windows)
  ├─ Local Agents (T3 Code / Codex / Antigravity)
  └─ dot-bridge CLI (LAN HTTP + Bearer token)
         │
         ▼
Always-on Host / NAS (Docker Compose)
  ├─ bridge-mcp (Python stdlib + SQLite WAL)
  │    ├─ MCP Streamable HTTP (/mcp): tools + events/subscribe + challenge
  │    ├─ LAN Dispatch API (/api/*): create task, query status/result
  │    └─ Signed Webhook Sender ──(HMAC-SHA256)──▶ connectors.api.openai.com
  │                                                      │
  └─ tunnel-client (ghcr.io/openai/tunnel-client)        ▼
       └──(Outbound HTTPS)──▶ OpenAI Tunnel ◀──▶ ChatGPT / Dot
```

## Status

Currently in **scaffold / planning** stage. See:

- [Project Profile](docs/project-profile.md)
- [Implementation Plan](docs/PLAN.md)
- [MCP Events & Bidirectional API Spec](docs/MCP_EVENTS_SPEC.md)
- [Deployment & Secrets Guide](docs/DEPLOYMENT.md)

## Security & Privacy Guarantees

- **Zero secrets in Git**: All runtime credentials (`OPENAI_TUNNEL_ID`, `OPENAI_TUNNEL_API_KEY`, `BRIDGE_DISPATCH_TOKEN`) live outside Git in `.env` or CI secrets.
- **Strict callback host allowlist**: Outbound webhook delivery only permits explicitly approved HTTPS hosts (default allowlist: `connectors.api.openai.com`).
- **No arbitrary shell execution**: The bridge stores bounded task payloads and structured results only; it never exposes arbitrary command execution or unrestricted filesystem access.
- **Event payload minimization**: Webhook events carry only `queue_id`, `task_id`, and `kind`; Dot retrieves full task details over the authenticated MCP tool channel.

## License

MIT (pending final selection prior to public release).
