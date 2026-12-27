# dot-bridge Agent Guide

This file governs all AI agents and contributors working in this repository. Before editing code, read `docs/project-profile.md`, `docs/PLAN.md`, and `docs/MCP_EVENTS_SPEC.md`.

## Core Principles

1. **Minimal runtime, zero unnecessary bloat**: Prefer Python 3.12+ standard library (`http.server`, `sqlite3`, `hmac`, `hashlib`, `urllib`/`http.client`) for `bridge-mcp` and the workstation CLI unless a real consumer justifies adding a third-party dependency.
2. **Strict security boundaries**:
   - Never expose arbitrary shell execution or unrestricted filesystem tools through `bridge-mcp`.
   - Enforce an explicit HTTPS callback host allowlist (default: `connectors.api.openai.com`) and reject non-HTTPS, embedded credentials, redirects, or unapproved hosts.
   - Sign all MCP Events webhook deliveries using Standard Webhooks (`HMAC-SHA256`) with `whsec_` base64 keys validated to 24–64 decoded bytes.
   - Authenticate all LAN dispatch/query endpoints (`/api/*`) with constant-time Bearer token comparison (`hmac.compare_digest`); never log secrets, tokens, `whsec_` keys, or raw task bodies in error/status outputs.
3. **Clear module boundaries**:
   - `bridge_mcp/` — Core server package: MCP JSON-RPC & Events protocol, SQLite WAL storage, Standard Webhooks outbox worker, LAN API, `/healthz` & `/readyz`.
   - `cli/` — Lightweight workstation CLI (`dot-bridge`) and optional agent skill templates.
   - `docs/` — Architecture, protocol contract, project profile, and deployment runbooks.
   - `.forgejo/workflows/` — Executable NAS CI/CD workflows (only once runnable code and Dockerfiles exist).
   - `.t3-work/` — Local gitignored orchestration ledger and handoff notes (never committed).

## Data & Persistence Constraints

- Persistent state lives in a single SQLite database (`BRIDGE_DATA_DIR/state.sqlite`) using WAL mode, `foreign_keys = ON`, and `busy_timeout`.
- All IDs use deterministic or random ASCII-safe formats (`task-<hex>`, `evt_<hex>`, `sub_<hex>`); timestamps use UTC RFC 3339 (`...Z`).
- Subscription callback secrets (`whsec_...`) must never be returned by status, list, or health endpoints.
- Enforce bounded queue/storage limits and idempotency keys (`source` + `idempotency_key`) to prevent duplicate dispatch loops.

## Branching, Remotes & CI/CD

- **Daily development**: commit and push on `dev`. Never merge to `main`, push to `main`, tag, or deploy without explicit user authorization.
- **Remote roles**:
  - `origin`: Canonical private/self-hosted Forgejo remote (runs NAS CI/CD).
  - `github`: Mirror remote (code visibility/backup only; no production deploy workflows).
- **CI/CD discipline**: PRs and `dev` run validation/build checks only and never touch production containers or secrets. Only `main` push or explicit `workflow_dispatch` may deploy.

## Verification & Testing Cadence

- Follow `project-engineering-standards`:
  - **Routine development**: run targeted static checks (syntax/typecheck, `ruff`/`py_compile`, `docker compose config`, `git diff --check`) and focused smoke verification. Do **not** add sprawling unit test suites or run full test suites on every routine edit.
  - **Stage / version finish**: compile a minimal high-value test checklist covering security/data invariants (HMAC signing, challenge verification, subscription lifecycle, idempotency, Bearer auth, result reporting) and execute before release.
- **Privacy gate before every commit and push**:
  - Never commit `.env`, real API keys, `tunnel_id`, dispatch tokens, private domain names, LAN/WAN IPs, personal emails, or host user paths.
  - Use the approved public/noreply Git identity configured in this repository.
