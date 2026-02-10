---
title: "Response to Review of Modal + Spoon-bot Agent Sandbox Implementation Proposal"
date: 2026-02-08
review: claude-notes/modal-spoonbot-sandbox-impl-proposal-review-claude.md
proposal: claude-notes/modal-spoonbot-sandbox-impl-proposal.md
---

## Blockers

### B1. Spoon-bot Gateway Never Validated

**AGREE.**

This is the highest-risk item and the reviewer is right to flag it. The entire
architecture hinges on Gateway mode behaving as documented, and we have zero
runtime evidence.

**Changes:**
- Add **Phase 0: Spoon-bot Validation Spike (2-3 days)** before Phase 1.
- Spike scope: clone spoon-bot, run Gateway locally, connect via WebSocket,
  send a chat message, observe event stream format, test `confirm.request` /
  `confirm.respond` round-trip, verify session persistence across Gateway
  restart.
- Spike deliverable: a short findings document listing actual vs documented
  event formats, any deviations, and a go/no-go recommendation.
- If Gateway does not work as documented, the fallback is to run spoon-bot in
  CLI mode via PTY (streaming stdout), which changes Phase 2 significantly
  but leaves all other phases intact.

### B2. Terminal Architecture Contradiction

**AGREE.**

The architecture diagram (Section 3) shows `gRPC -> exec(pty)` for terminal,
but Phase 4 selects Option A (ttyd, direct WebSocket on port 8081). These
contradict each other. Additionally, the tunnel URL manipulation code
(`strings.Replace(":8080", ":8081")`) is wrong -- Modal tunnels are
domain-based, not port-based.

**Changes:**
- Commit to **Option A (ttyd)** as the terminal approach.
- Update architecture diagram: replace `gRPC -> exec(pty)` with
  `WS Proxy -> ttyd :8081 (tunnel)` for the terminal path.
- Add 8081 to `encrypted_ports=[8080, 8081]` in sidecar code.
- Retrieve ttyd tunnel URL separately via `sandbox.tunnels()[8081]`.
- Store `terminal_tunnel_url` as a separate column in `chats` table alongside
  `tunnel_url` (gateway).
- Return both URLs in `CreateResponse` and `ResumeResponse` proto messages
  (add `string terminal_tunnel_url` field).
- Remove the broken `strings.Replace(":8080", ":8081")` code entirely.

### B3. gRPC Bridge Error Handling Undefined

**AGREE.**

The proposal lacks operational design for the most critical inter-process
boundary. Every sandbox operation flows through gRPC and failures are
inevitable.

**Changes -- add a "gRPC Operational Design" section:**

**Per-RPC timeouts:**

| RPC | Timeout | Rationale |
|-----|---------|-----------|
| CreateSandbox | 180s | Image pull + gateway startup + health check |
| StopSandbox | 120s | rsync + snapshot (55s limit) + terminate |
| ResumeSandbox | 180s | Snapshot restore + gateway startup |
| DestroySandbox | 30s | Terminate + volume delete |
| ExecCommand | Configurable (default 60s) | User-facing, varies by command |
| ListFilesOffline | 30s | Volume listing |
| ReadFileOffline | 30s | Volume read |
| GetTunnelURL | 10s | Simple lookup |

**Health checking:** Add `grpc.health.v1.Health` to the Python sidecar. Go
backend checks sidecar health on startup and before first request after a
configurable silence period (30s). If unhealthy, return 503 to the caller.

**Retry policy:** Retry transient gRPC errors (UNAVAILABLE, DEADLINE_EXCEEDED)
up to 2 times with exponential backoff (1s, 3s). Non-retryable:
INVALID_ARGUMENT, NOT_FOUND, ALREADY_EXISTS.

**Partial failure on stop:** If rsync succeeds but `snapshot_filesystem()`
fails, keep the sandbox alive, return error to user with the message "Snapshot
failed, sandbox still running. Retry or destroy." Do not terminate a sandbox
whose state has not been captured.

## Concerns

### C1. Missing WebSocket Connection Lifecycle

**AGREE.**

The proposal treats the upstream WebSocket as a simple dial-and-forget
connection. Real-world browser refreshes, network drops, and Gateway restarts
are not handled.

**Changes:**
- Add a `ConnectionManager` in Go that maintains a map of
  `chatID -> upstream WebSocket connection`.
- On browser reconnect, reuse existing upstream connection if alive. If dead,
  re-dial to the current tunnel URL.
- On upstream WebSocket drop, attempt reconnection with backoff (3 attempts,
  1s/2s/4s). If all fail, refresh tunnel URL via `sidecar.GetTunnelURL()` and
  retry once more.
- Defer spoon-bot session management (`session.switch`, `session.list`) to
  post-MVP. For MVP, each browser WebSocket gets one upstream connection. This
  is sufficient for single-active-chat.

### C2. rsync Scope Mismatch with Volume Mount

**AGREE partially.** The reviewer correctly identifies the missing restore
step, but the concern is less severe than it appears.

**Clarification:** The Volume rsync is **purely for offline file access** (browsing
files when sandbox is stopped). `snapshot_filesystem()` captures the entire
rootfs including `/home/user/`, so on resume, all files and installed packages
are restored from the snapshot. The Volume is not used for restore.

**Changes:**
- Add an explicit note in the proposal: "Volume rsync is for offline file
  access only. `snapshot_filesystem()` handles full state restore on resume.
  Volume serves as a read-only view when sandbox is stopped."
- Add a fallback restore step for the edge case where a snapshot is lost
  (Modal outage, snapshot expiry): on resume, if `Image.from_id()` fails,
  create a fresh sandbox and copy `/persist/` to `/home/user/` as a
  degraded-mode restore. This loses installed packages but preserves files.

### C3. Effort Estimate Likely Low

**AGREE.**

The reviewer's adjusted estimate of 28-40 days is more realistic. Phase 1
underestimates gRPC setup friction, Modal SDK learning curve, and
cross-process debugging time. Phase 3 underestimates frontend work without
a UI template.

**Changes:**
- Phase 0 (new, spike): 2-3 days
- Phase 1: 8-12 days (was 6-8)
- Phase 2: 3-5 days (unchanged)
- Phase 3: 8-12 days (was 5-8)
- Phase 4: 3-4 days (unchanged)
- Phase 5: 3-4 days (unchanged)
- Phase 6: 2-3 days (unchanged)
- **Revised total: 29-43 days**

### C4. Modal Tunnel URL Stability

**AGREE.**

Tunnel URL staleness is a real risk with silent failure mode.

**Changes:**
- Implement **refresh-on-failure** strategy: when WebSocket dial to the cached
  tunnel URL fails, call `sidecar.GetTunnelURL(sandbox_id)` to get a fresh
  URL, update the DB, and retry the dial.
- Add a **periodic refresh** every 10 minutes as background goroutine per
  active chat. If the URL changed, update DB and log a warning.
- No need for connection pooling to tunnel URLs -- they are per-sandbox and
  change infrequently.

### C5. No Message History Persistence Design

**AGREE.**

This was an oversight. Message persistence and retrieval are core to the chat
experience.

**Changes:**
- Add `GET /api/v1/chats/{id}/messages` to the API endpoint list. Returns
  paginated messages ordered by `created_at ASC`.
- **Persistence strategy:**
  - Save user message on send (before forwarding to spoon-bot).
  - Save final assistant response on `agent.complete` event.
  - Save tool calls as separate messages with `role=tool` and the tool name,
    arguments, and result in `metadata_json`.
  - Do not save streaming partial messages; only the final aggregated result.
- **Page refresh flow:** Frontend calls `GET /api/v1/chats/{id}/messages` on
  mount, renders history, then opens WebSocket for live messages. If WebSocket
  reconnects mid-conversation, the partially streamed message is lost (user
  sees the last saved complete message). This is acceptable for MVP.

## Questions for Author -- Answers

**Q1. Is the Volume rsync purely for offline file access, or also a
backup/restore mechanism?**

Purely for offline file access. `snapshot_filesystem()` is the restore
mechanism. See C2 response for fallback strategy when snapshot is lost.

**Q2. Has spoon-bot Gateway mode been tested locally?**

No. The integration is based entirely on reading spoon-bot source code. This
is exactly why B1 (Phase 0 spike) is accepted. No implementation work should
begin until Gateway is validated.

**Q3. Multiple concurrent chats per user from day one?**

Single-active-chat is acceptable for MVP. The DB schema already supports
multiple chats per user (list endpoint exists), but only one sandbox runs at a
time. Concurrent sandboxes add Modal cost management complexity that is
unnecessary for initial validation.

**Q4. Preference between chi and echo for Go HTTP framework?**

Implementer decides. Both are adequate. Mild preference for `chi` due to
stdlib `net/http` compatibility (handlers are `http.HandlerFunc`, no framework
lock-in). But this is not a decision that affects the proposal.

**Q5. llm_api_key stored in plaintext -- acceptable for MVP?**

Yes, encryption at rest (PostgreSQL column-level or `pgcrypto`) is sufficient
for MVP. A secrets manager (Vault, AWS Secrets Manager) is overkill at this
stage and adds operational complexity. The API key is encrypted in transit
(TLS to DB) and the DB itself should have encryption at rest enabled. Add a
note to the proposal: "Migrate to a secrets manager when multi-tenant or
production deployment is planned."