---
title: "Review of Modal + Spoon-bot Agent Sandbox Implementation Proposal"
reviewed: 2026-02-07
proposal: claude-notes/modal-spoonbot-sandbox-impl-proposal.md
verdict: NOT_READY
blockers: 3
concerns: 5
---

## Verdict

**NOT_READY** - Well-structured proposal with strong architecture, but three
blockers must be resolved before implementation: unvalidated spoon-bot
Gateway integration, contradictory terminal architecture, and missing error
handling/retry design for the gRPC bridge.

## Strengths

- Go + Python sidecar split is well-justified and cleanly separated via gRPC
- Proto definition is comprehensive and covers all sandbox lifecycle operations
- Data flow diagrams are clear and show the full request path for every operation
- Phase ordering is logical -- backend first, proxy second, frontend third
- Acceptance criteria are concrete and testable (apt install mysql-client test)
- Correctly identifies Modal's snapshot_filesystem() as the right persistence mechanism
- File access routing (running vs stopped) is clean with unified API surface

## Review Summary

| Dimension | Status | Action Required |
|-----------|--------|-----------------|
| Problem Understanding | OK | - |
| Completeness | CONCERN | Missing flows: see details |
| Technical Approach | BLOCKER | Terminal arch contradiction, untested spoon-bot Gateway |
| Assumptions & Risks | BLOCKER | Spoon-bot assumptions unvalidated |
| Scope Appropriateness | OK | - |
| Workload Size | CONCERN | Effort estimate likely low |
| Implementation Readiness | BLOCKER | gRPC error handling undefined |
| Open Questions | CONCERN | Several unresolved |

## Blockers (Must Fix)

### B1. Technical Approach: Spoon-bot Gateway Never Validated

- **Issue**: The entire system depends on spoon-bot's Gateway mode
  (`/v1/ws` WebSocket) working as documented, but the comparison report
  flags it as "19 commits, 1 star, untested in production, HIGH RISK."
  No spike or prototype has validated that:
  1. `agent.process(message)` actually produces the documented streaming events
  2. The WebSocket connection stays stable under normal use
  3. The confirmation flow (`confirm.request`/`confirm.respond`) works end-to-end
  4. Session persistence across Gateway restarts works
- **Location**: Section 4 (Data Flow), Section 8 (Risks)
- **Suggestion**: Add a **Phase 0: Spoon-bot Validation Spike (2-3 days)**
  before Phase 1. Clone spoon-bot, run Gateway locally, connect via WebSocket,
  send messages, verify event format, test tool calls. Document actual message
  format vs documented format. This eliminates the single largest risk before
  committing to the architecture. If Gateway doesn't work as expected, the
  entire proposal needs revision.

### B2. Technical Approach: Terminal Architecture Contradiction

- **Issue**: Section 3 (Architecture diagram, line 50) shows terminal going
  through `gRPC -> exec(pty)` but Phase 4 (Section 5, line 617) chooses
  Option A (ttyd on port 8081, direct WebSocket proxy). These contradict
  each other. Additionally:
  1. The sandbox image exposes port 8081 for ttyd, but `encrypted_ports=[8080]`
     in the sidecar code (line 337) only exposes 8080. ttyd port 8081 is
     **never exposed through Modal tunnels**.
  2. The terminal URL construction `strings.Replace(chat.TunnelURL, ":8080", ":8081", 1)`
     (line 632) assumes tunnel URLs contain port numbers. Modal tunnel URLs
     are domain-based (e.g., `https://abc123.modal.run`), not port-based.
     Each port gets its own tunnel URL.
- **Location**: Section 3 diagram vs Section 5 Phase 4; sidecar code line 337
- **Suggestion**: Pick one terminal approach and fix consistently:
  - If ttyd: Add 8081 to `encrypted_ports=[8080, 8081]`, get the ttyd
    tunnel URL separately from `sandbox.tunnels()[8081]`, store it in DB
    alongside the gateway tunnel URL, return it in CreateResponse/ResumeResponse.
  - If gRPC streaming PTY: Add a streaming RPC `StreamPTY` to the proto,
    update the architecture diagram.
  - Update the architecture diagram to match the chosen approach.

### B3. Implementation Readiness: gRPC Bridge Error Handling Undefined

- **Issue**: The gRPC bridge between Go and Python is the critical path for
  every sandbox operation, but there's no design for:
  1. **Sidecar unavailability**: What happens if the Python sidecar crashes
     or is restarting when Go calls it? No retry policy defined.
  2. **Long-running operations**: `CreateSandbox` and `ResumeSandbox` can
     take 30-60+ seconds (image pull + gateway startup + health check).
     gRPC default timeout is 5s. No timeout configuration shown.
  3. **Partial failure during stop**: If rsync succeeds but
     `snapshot_filesystem()` fails (55s timeout), the sandbox may be in
     an inconsistent state. No rollback or retry strategy.
  4. **Sidecar health checking**: Go backend has no way to verify sidecar
     is alive before sending requests.
- **Location**: Section 5 Phase 1 (sidecar code), proto definition
- **Suggestion**: Add a section on gRPC operational design:
  - Define timeouts per RPC (Create: 120s, Stop: 90s, Resume: 120s,
    Destroy: 30s, Exec: configurable, ListFiles/ReadFile: 30s)
  - Add gRPC health checking (`grpc.health.v1.Health`)
  - Define retry policy for transient failures
  - Define partial failure handling for stop flow (snapshot fails ->
    keep sandbox alive, return error, let user retry)

## Concerns (Should Fix)

### C1. Completeness: Missing WebSocket Connection Lifecycle

- **Issue**: The WebSocket proxy in Phase 2 dials a new connection to
  spoon-bot for every browser WebSocket connection. But:
  1. No connection pooling or reuse strategy
  2. No handling for spoon-bot Gateway restarts (tunnel URL changes)
  3. No reconnection logic when the upstream WebSocket drops
  4. No design for what happens when user refreshes the browser
     (new WS connection, but spoon-bot session state?)
  5. Spoon-bot supports session management (`session.switch`,
     `session.list`) but the proposal doesn't use it
- **Location**: Section 5 Phase 2
- **Suggestion**: Design the WebSocket connection lifecycle:
  browser reconnect -> resume existing spoon-bot session (not create new).
  Use spoon-bot's `session.switch` method. Consider a connection manager
  in Go that maintains persistent upstream connections.

### C2. Completeness: rsync Scope Mismatch with Volume Mount

- **Issue**: Stop flow runs `rsync -a --delete /home/user/ /persist/`.
  But the Volume is mounted at `/persist` inside the sandbox. This means
  the rsync **writes to the Volume mount**, which is correct. However,
  on resume, files are in `/persist/` but the user's home is `/home/user/`.
  There's no mechanism to copy `/persist/` back to `/home/user/` on resume.
  The snapshot handles rootfs, but Volume-synced files aren't restored to
  their original location.
- **Location**: Section 4, Flow 3.3 and 3.4
- **Suggestion**: Clarify the purpose of the Volume rsync. If it's for
  offline file access only (not restore), say so explicitly. If it's also
  for restore (when snapshot is lost), add a resume step that copies
  `/persist/` back to `/home/user/`. Consider whether `snapshot_filesystem()`
  already captures `/home/user/` (it does -- it captures ALL rootfs changes),
  making the rsync purely for offline Volume access.

### C3. Workload Size: Effort Estimate Likely Low

- **Issue**: Phase 1 is estimated at 6-8 days but includes: Go project
  scaffold, gRPC proto + codegen, Python sidecar, DB migrations, sqlc
  setup, all REST endpoints, JWT auth, docker-compose, and Modal
  integration testing. This is substantial for a greenfield Go project.
  Phase 3 (frontend) at 5-8 days is also tight for chat UI + file
  browser + terminal + settings from scratch.
- **Location**: Section 9
- **Suggestion**: Phase 1 is more likely 8-12 days (includes gRPC setup
  friction, Modal SDK learning curve, debugging cross-process issues).
  Phase 3 is more likely 8-12 days unless using a UI template. Total
  estimate should be **28-40 days** rather than 22-32. This doesn't
  change the recommendation but sets more realistic expectations.

### C4. Assumptions & Risks: Modal Tunnel URL Stability

- **Issue**: Tunnel URLs are cached in `chats.tunnel_url` (line 402) and
  used for WebSocket proxying. But tunnel URLs may change if:
  1. Modal rotates tunnel endpoints (undocumented behavior)
  2. Sandbox restarts internally (not via our stop/resume)
  3. Network interruption causes tunnel reconnection
  If the cached URL becomes stale, all WebSocket connections break silently.
- **Location**: Section 7 (Startup Sequence), DB schema
- **Suggestion**: Add a tunnel URL refresh mechanism. On WebSocket dial
  failure, call `sidecar.GetTunnelURL()` to get a fresh URL. Consider
  a periodic refresh (every 5 min) or refresh-on-failure strategy.

### C5. Completeness: No Message History Persistence Design

- **Issue**: The proposal mentions `h.db.SaveMessage()` in the WebSocket
  proxy (line 510) but doesn't design how message history is loaded on
  page refresh or reconnection. Questions:
  1. Are user messages saved when sent, or only assistant messages?
  2. How is the message list loaded on page load? (GET endpoint missing
     from the API list)
  3. Tool calls and their results -- are they saved as separate messages
     or embedded in assistant messages?
  4. What about streaming partial messages -- is only the final result saved?
- **Location**: Section 5 Phase 2, API endpoint list
- **Suggestion**: Add `GET /api/v1/chats/{id}/messages` to the API list.
  Define the message persistence strategy: save user message on send,
  save final assistant response on `agent.complete`, save tool calls as
  metadata. Design the message loading flow for page refresh.

## Questions for Author

1. Is the Volume rsync purely for offline file access, or also intended as
   a backup/restore mechanism independent of snapshot_filesystem()?
2. Has spoon-bot Gateway mode been tested locally at all, or is the entire
   integration based on reading source code?
3. Should the Go backend support multiple concurrent chats per user from
   day one, or is single-active-chat acceptable for MVP?
4. Is there a preference between `chi` and `echo` for the Go HTTP framework,
   or should the implementer decide?
5. The `llm_api_key` is stored in plaintext in PostgreSQL (Section 6a).
   Is encryption at rest acceptable for MVP, or should it use a secrets
   manager?
