---
title: Review of Spoon-bot Integration in Claudex via Gateway Proxy
reviewed: 2026-02-08
proposal: claude-notes/spoonbot-claudex-integration-proposal.md
verdict: NOT_READY
blockers: 5
concerns: 5
---

## Verdict

NOT_READY - Strong reuse-first direction, but current proposal has several implementation-breaking gaps: spoon-bot requires Python 3.12 while the sandbox image ships Python 3.11, the proposed startup command does not start the HTTP/WebSocket Gateway, and the chosen Gateway port (8080) conflicts with Claudex's user-app/preview port model.

## Strengths

- Uses Claudex's existing stream contract (`StreamEvent`) and keeps Redis/SSE/frontend unchanged
- Correctly identifies Claude-coupled layers and proposes parallel files (low regression risk)
- Defines a clear event translation strategy (text, tools, confirmations) aligned with the frontend's expectations
- Calls out expected feature gaps vs Claude (no cost/context usage/queue injection) and scopes those per agent

## Review Summary

| Dimension | Status | Action Required |
|-----------|--------|-----------------|
| Problem Understanding | OK | - |
| Completeness | CONCERN | See C3, C4 |
| Technical Approach | CONCERN | See C2 |
| Assumptions & Risks | BLOCKER | See B1, B2, B3 |
| Scope Appropriateness | OK | - |
| Workload Size | CONCERN | See C5 |
| Implementation Readiness | BLOCKER | See B1, B2, B3, B4, B5 |
| Open Questions | CONCERN | See C1 |

## Blockers (Must Fix)

### B1: Sandbox image Python version incompatible with spoon-bot

- **Issue**: spoon-bot requires Python >=3.12, but Claudex's sandbox image installs Python 3.11.
- **Location**: Proposal Section 7c (Dockerfile install); `sandbox/docker/Dockerfile:45-48`.
- **Evidence**: `sandbox/docker/Dockerfile:45` installs `python3.11 python3.11-venv python3.11-dev`. spoon-bot `pyproject.toml` at commit `e8d4868` sets `requires-python = ">=3.12"` (https://github.com/XSpoonAi/spoon-bot/blob/e8d486816f85ce53da631a2b5fabd46be189cd69/pyproject.toml).
- **Suggestion**: Update the proposal with a concrete Python 3.12 plan (upgrade system python in the sandbox image or run spoon-bot in a dedicated py3.12 venv) and explicitly validate Claude CLI + OpenVSCode + existing tooling after the upgrade.

### B2: Proposed startup command does not start the HTTP/WebSocket Gateway

- **Issue**: Proposal starts `spoon-bot gateway ...` and expects `/v1/ws`, but `spoon-bot gateway` runs the channel manager and does not start the FastAPI WebSocket server.
- **Location**: Proposal Section 7b uses `"spoon-bot gateway --no-cli --port 8080 &"` (`claude-notes/spoonbot-claudex-integration-proposal.md:289-295`) and Section 4 assumes `WS /v1/ws?api_key=...`.
- **Evidence**: `spoon_bot/cli.py` defines `spoon-bot gateway` with only `--cli/--no-cli`, `--model`, `--workspace` and it calls `ChannelManager.start()` (no HTTP server) (https://raw.githubusercontent.com/XSpoonAi/spoon-bot/e8d486816f85ce53da631a2b5fabd46be189cd69/spoon_bot/cli.py). The HTTP gateway is in `spoon_bot/gateway/server.py` and is started via uvicorn factory, exposing `/v1/ws` (https://raw.githubusercontent.com/XSpoonAi/spoon-bot/e8d486816f85ce53da631a2b5fabd46be189cd69/spoon_bot/gateway/server.py).
- **Suggestion**: Change the design to start the FastAPI gateway explicitly (e.g. `uvicorn spoon_bot.gateway.server:create_app --factory --host 0.0.0.0 --port <PORT>`). Also remove the unsupported `--port` flag from the `spoon-bot gateway` command.

### B3: Port 8080 is a user-app/preview port; using it for Gateway risks collisions and exposure

- **Issue**: Proposal binds the Gateway on port 8080 inside the sandbox; 8080 is part of Claudex's `DOCKER_AVAILABLE_PORTS` and is not excluded from preview, so it can collide with user workloads and will surface as a preview link.
- **Location**: Proposal Sections 3/4/7b; `backend/app/constants.py:33-67`; `sandbox/docker/Dockerfile:113`; `backend/app/services/sandbox_providers/modal_provider.py:106`.
- **Evidence**: `backend/app/constants.py:33-50` includes 8080 in `DOCKER_AVAILABLE_PORTS`. `backend/app/constants.py:57-67` excludes IDE/VNC/CDP/etc but not 8080. The sandbox image exposes 8080 (`sandbox/docker/Dockerfile:113`). Modal tunnels only include `encrypted_ports=DOCKER_AVAILABLE_PORTS` (`backend/app/services/sandbox_providers/modal_provider.py:106`).
- **Suggestion**: Reserve a dedicated internal port for spoon-bot (e.g. 8686). Add it to `DOCKER_AVAILABLE_PORTS`, add it to `EXCLUDED_PREVIEW_PORTS`, update the sandbox Dockerfile `EXPOSE`, and document that this port is not a user preview surface.

### B4: Provider-agnostic Gateway URL resolution is unspecified (and Docker local is tricky)

- **Issue**: Proposal assumes it can "get tunnel URL for port 8080 from sandbox provider" but Claudex has no `SandboxProvider.get_port_url(sandbox_id, port)` API. Reusing `get_preview_links()` conflicts with hiding the Gateway port and can produce host-local URLs not reachable from backend/Celery containers.
- **Location**: Proposal Section 6a step 1; `backend/app/services/sandbox_providers/base.py:149-181` (no port-url method); `backend/app/core/config.py:139` (`DOCKER_PREVIEW_BASE_URL = "http://localhost"`).
- **Evidence**: `backend/app/services/sandbox_providers/base.py` exposes `get_preview_links()` and `get_ide_url()` / `get_vnc_url()` but no generic port resolver. Docker provider preview URLs default to host `localhost` (`backend/app/core/config.py:139`), which is not the same `localhost` for `api`/`celery-worker` containers.
- **Suggestion**: Define an explicit backend-facing port resolver (e.g. `SandboxProvider.get_port_url(sandbox_id, port)`) implemented per provider (Modal: `tunnels[port].url`; E2B: `https://{port}-{id}.e2b.dev`; Docker: Traefik subdomain or attach backend containers to `claudex-sandbox-net`). Alternatively, scope MVP to Modal only and document why.

### B5: Agent selection semantics are inconsistent (per-chat goal vs per-user storage)

- **Issue**: Goal says users select the agent per chat, but the proposed schema change adds `agent_backend` only to `user_settings`, making it a global default.
- **Location**: Proposal Section 1 vs Section 7d (`ALTER TABLE user_settings ... agent_backend`).
- **Impact**: Without a per-chat source of truth, the system cannot support mixed-agent chats and the UI/DB model will need a later migration.
- **Suggestion**: Decide and document: (a) MVP is per-user default only (update Goal and UI copy), or (b) add `agent_backend` to `chats` (or a join table) and treat user_settings as default for new chats.

## Concerns (Should Fix)

### C1: Frontmatter claims `open_questions: 0` but key decisions are still open

- **Issue**: The document sets `open_questions: 0`, but port choice, provider support matrix, and agent selection scope are unresolved.
- **Location**: Frontmatter (`claude-notes/spoonbot-claudex-integration-proposal.md:8-9`) and Sections 4/7/7d.
- **Suggestion**: Add an Open Questions section (3-6 items) with explicit resolution criteria so the implementation plan doesn't stall.

### C2: Gateway process lifecycle/robustness needs a clearer plan

- **Issue**: Proposal starts the Gateway via shell backgrounding (`&`) and doesn't describe how to stop/restart it, capture logs, or avoid multiple Gateways.
- **Location**: Proposal Section 7b (`claude-notes/spoonbot-claudex-integration-proposal.md:289-297`).
- **Evidence**: `SandboxProvider.execute_command()` already supports `background` (`backend/app/services/sandbox_providers/base.py:173-181`), which is safer than `&`.
- **Suggestion**: Use `background=True` and define: idempotent startup (detect if already running), log location, and cleanup on sandbox delete.

### C3: Tool event correlation needs a strategy beyond `tool_name -> uuid`

- **Issue**: spoon-bot tool events don't include a call id; mapping `tool_name` to a single uuid breaks when the same tool is called multiple times.
- **Location**: Proposal Section 5/6b.
- **Suggestion**: Track a per-tool FIFO (push on tool_call, pop on tool_result) or maintain a global call stack. Document limitations or upstream a `tool_call_id` into spoon-bot events.

### C4: Security posture of exposing the Gateway over provider URLs is underspecified

- **Issue**: Gateway is reachable via provider URLs; proposal doesn't define API key generation, storage, rotation, or how to ensure the Gateway port is not exposed via preview features.
- **Location**: Proposal Section 4 (`WS /v1/ws?api_key=<key>`), Section 11 (Risks).
- **Suggestion**: Generate per-chat random API key, store as encrypted secret, inject via env var, add the Gateway port to `EXCLUDED_PREVIEW_PORTS`, and consider rate limiting.

### C5: Timeline likely needs adjustment once blockers are addressed

- **Issue**: The 11-15 day estimate excludes time/risk for Python 3.12 upgrade, port reservation plumbing, and provider reachability changes.
- **Location**: Proposal Section 13 (Phases).
- **Suggestion**: Re-estimate with explicit tasks for Python upgrade, port plumbing (constants + Dockerfile + Modal encrypted ports), and provider URL resolution. The Phase 0 spike is a good start; add 1-2 days buffer for integration edge cases.

## Questions for Author

- Which sandbox providers are in-scope for MVP (Modal only, Modal+E2B, all three including local Docker)?
- Do we want the spoon-bot Gateway port strictly internal (not shown in preview links), or is it acceptable to expose it with API-key auth?
- Should agent selection be stored per chat, or per user default + per chat override?
- Are we intentionally starting the HTTP gateway via uvicorn (`spoon_bot.gateway.server:create_app`) instead of `spoon-bot gateway`?
- Are we willing to upgrade the sandbox image to Python 3.12 globally, or do we want a dedicated py3.12 venv for spoon-bot only?
