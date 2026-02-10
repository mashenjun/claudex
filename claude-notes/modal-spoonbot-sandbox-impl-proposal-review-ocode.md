---
title: Review of Modal + Spoon-bot Agent Sandbox Implementation Proposal
reviewed: 2026-02-07
proposal: claude-notes/modal-spoonbot-sandbox-impl-proposal.md
verdict: NOT_READY
blockers: 3
concerns: 4
---

## Verdict

NOT_READY - Proposal is well-structured with thorough happy-path design, but makes a greenfield-vs-reuse decision based on overstated coupling analysis, introduces an unnecessary Go+Python sidecar architecture when simpler options exist, and builds 22-32 days of work on an unverified dependency.

## Strengths

- Thorough data flow diagrams for all major operations (create, chat, stop, resume, file access)
- Complete gRPC proto definition with well-typed messages
- Concrete Python sidecar implementation showing exactly how Modal SDK calls map
- Clear phased delivery with per-phase deliverables and acceptance criteria
- Risk table identifies real concerns (snapshot timeout, 24h limit, Gateway instability)
- Correct Modal SDK API usage -- all claimed APIs verified against source code

## Review Summary

| Dimension | Status | Action Required |
|-----------|--------|-----------------|
| Problem Understanding | CONCERN | See C1 |
| Completeness | CONCERN | See C2 |
| Technical Approach | BLOCKER | See B1, B2 |
| Assumptions & Risks | BLOCKER | See B3 |
| Scope Appropriateness | BLOCKER | See B1 |
| Workload Size | CONCERN | See C3 |
| Implementation Readiness | CONCERN | See C4 |
| Open Questions | OK | - |

## Blockers (Must Fix)

### B1: Greenfield decision based on overstated coupling analysis

- **Issue**: Section 2 and the referenced `sandbox-approach-comparison.md` reject "Modify Claudex" (Approach 1) due to "7 coupling points to `claude_agent_sdk`, 3 rated Hard." Code inspection reveals the coupling is confined to replaceable layers, not the reusable infrastructure.
- **Location**: Section 2 (Language Strategy), and the upstream `sandbox-approach-comparison.md`
- **Evidence**: The `claude_agent_sdk` coupling exists only in:
  - `BaseSandboxTransport` (367 lines) - builds Claude CLI command, parses NDJSON
  - `ModalSandboxTransport` (138 lines) - extends BaseSandboxTransport
  - `StreamProcessor` (189 lines) - maps Claude event types
  - `ClaudeAgentService` (661 lines) - orchestrates transport + processor

  These would be **replaced** (new files), not refactored. Meanwhile, the following are agent-agnostic and fully reusable:
  - `SandboxProvider` base + `ModalSandboxProvider` (444 lines) - zero `claude_agent_sdk` imports
  - All API routes, DB models, auth, migrations
  - Full frontend (chat, terminal, file browser, VS Code, VNC)
  - Redis streaming infrastructure, Celery workers, terminal WebSocket
- **Suggestion**: Re-evaluate Approach 1. Writing a `SpoonBotTransport` + `SpoonBotStreamProcessor` + `SpoonBotAgentService` (~450 lines total of new code) integrates spoon-bot into Claudex without touching any Claude-coupled files. Estimated effort: 12-16 days vs. 22-32 days greenfield. This also gives users the ability to switch between Claude and spoon-bot agents.

### B2: Go + Python sidecar architecture is unnecessary

- **Issue**: The proposal's core architectural premise (Section 2, lines 19-35) is that Modal SDK requires Python, so a Python sidecar is needed alongside the Go backend. This premise is incorrect.
- **Location**: Section 2 (Language Strategy), Section 3 (Architecture Overview)
- **Evidence**: Modal has official **Go and JavaScript SDKs** (Beta, via `modal-labs/libmodal`) that can create sandboxes, exec commands, manage tunnels, and terminate sandboxes directly. The proposal states "Modal SDK has no Go equivalent" -- this is factually wrong.
- **Impact**: The entire gRPC sidecar layer (proto definition, code generation pipeline, two-process deployment, cross-process error propagation, sidecar health monitoring) exists to bridge a gap that doesn't exist.
- **Suggestion**: Either:
  (a) **Stay in Python** and extend Claudex (preferred -- proven, mature Modal SDK, reuse existing infra), or
  (b) **Go pure Go** with `modal-go` SDK, eliminating the sidecar entirely.
  The Go+Python hybrid is the worst of both worlds -- it adds operational complexity (two processes, gRPC boundary) for no architectural benefit.

### B3: Unverified dependency at the center of the architecture

- **Issue**: The entire system depends on spoon-bot Gateway's WebSocket API. The event translation table (Section 4, Phase 2a, lines 453-461) lists 7 event types and a confirmation protocol, but **none of these are verified against actual spoon-bot behavior**.
- **Location**: Phase 2a (Event translation layer), Phase 2c (Confirmation flow)
- **Evidence**: The comparison doc itself flags spoon-bot as "extremely early-stage (19 commits, 1 star, days old)" and rates the risk as HIGH. Despite this, the proposal commits to 22-32 days of development with zero validation.
- **Impact**: If spoon-bot Gateway emits different event names, uses a different WebSocket protocol, or lacks the confirmation mechanism, the entire WebSocket proxy layer (Phase 2, 3-5 days) must be redesigned. The event types `agent.thinking`, `agent.streaming`, `agent.tool_call`, `agent.tool_result`, `agent.complete` are assumed, not documented.
- **Suggestion**: Add a **2-day validation spike as Phase 0** before any implementation:
  1. Stand up spoon-bot Gateway in a container
  2. Send messages via WebSocket, capture actual event payloads
  3. Verify every event type in the translation table
  4. Test the confirmation protocol end-to-end
  5. Pin to a specific commit hash (the Dockerfile at line 799 uses unpinned `git+https://...`)

  If the spike fails, the entire proposal needs rethinking. Better to lose 2 days than 32.

## Concerns (Should Fix)

### C1: Problem Understanding -- scope mismatch with existing capabilities

- **Issue**: The proposal frames the goal as "Build an agent sandbox platform" (Section 1, line 12), but Claudex already IS an agent sandbox platform with Modal support. The actual delta is: (a) swap Claude CLI for spoon-bot, and (b) add snapshot/resume + Volume-based offline file access. The proposal conflates "add spoon-bot support" with "rebuild the entire platform."
- **Location**: Section 1 (Goal)
- **Suggestion**: Reframe the goal as "Add spoon-bot as an alternative agent in Claudex with snapshot/resume persistence." This scopes the work correctly and avoids rebuilding auth, DB, file browser, terminal, and frontend from scratch.

### C2: Completeness -- error handling gaps in critical paths

- **Issue**: The data flows (Section 4) describe only happy paths. Several failure scenarios have significant user impact:
  - `snapshot_filesystem()` has a 55s timeout (confirmed in Modal source: `sandbox.py:585`). The `StopSandbox` flow (lines 121-127) doesn't handle timeout failure. If snapshot fails, the user loses all rootfs changes (apt installs) and can't resume.
  - `CreateSandbox` (lines 76-94) has 5 sequential steps with no rollback. If healthcheck (step 5) fails, an orphaned sandbox and volume consume resources.
  - No circuit-breaker or retry pattern for the gRPC sidecar boundary.
  - No reconnection strategy for the WebSocket proxy when either side drops.
- **Location**: Section 4 (Data Flow), all subsections
- **Suggestion**: Add failure/rollback flows for at least: snapshot timeout, sandbox creation failure, and WebSocket disconnection. These don't need full code -- a bullet list of "on failure, do X" per step is sufficient.

### C3: Workload Size -- estimate seems optimistic given greenfield scope

- **Issue**: 22-32 days for a complete Go backend + Python sidecar + React frontend + gRPC pipeline + Modal integration + auth + DB + WebSocket proxy + terminal + file browser is aggressive. Phase 1 alone (6-8 days) includes: Go project scaffold, gRPC proto + codegen, Python sidecar, DB schema + migrations + sqlc, REST API with auth, and Modal sandbox lifecycle -- each of these is typically 1-2 days.
- **Location**: Section 9 (Effort Summary)
- **Suggestion**: If the greenfield approach is kept, add buffer. Realistic estimate is closer to 30-40 days (matching the comparison doc's original 27-40 estimate for Approach 2). If the Claudex-integration approach is adopted, 12-16 days is achievable since most infrastructure exists.

### C4: Implementation Readiness -- ttyd tunnel assumption unverified

- **Issue**: Phase 4 (lines 609-641) chooses ttyd on port 8081 inside the sandbox for terminal access. However, Modal's `encrypted_ports` must be declared at sandbox creation time (line 88). The proposal's `CreateSandbox` call only declares port 8080. Adding port 8081 requires modifying the create call, but more importantly, Modal tunnel URLs are per-sandbox (not per-port on the same host), so `strings.Replace(chat.TunnelURL, ":8080", ":8081", 1)` (line 632) is incorrect -- Modal tunnels don't use port numbers in the URL.
- **Location**: Phase 4a (Terminal relay), line 632-633
- **Evidence**: Modal's `sandbox.tunnels()` returns `dict[int, Tunnel]` where each port gets its own `Tunnel` object with a unique URL. You'd access `tunnels[8081].url`, not do string replacement on the 8080 URL.
- **Suggestion**: Fix the tunnel URL resolution for the terminal:
  1. Add 8081 to `encrypted_ports=[8080, 8081]` in CreateSandbox
  2. Return both tunnel URLs in the gRPC response
  3. Use `tunnels[8081].url` directly instead of string manipulation

## Questions for Author

- Is the Go language choice driven by a team skill preference, or purely by the (incorrect) assumption that Python can't handle the WebSocket concurrency? If the former, the modal-go SDK eliminates the sidecar.
- Has anyone actually run spoon-bot Gateway and observed its WebSocket events? If yes, the event translation table should cite the source. If no, the 2-day spike is mandatory.
- Is maintaining spoon-bot alongside Claude (dual-agent support) desirable? If so, extending Claudex is strictly better than a separate platform.
- The comparison doc's Approach 1 estimate (16-24 days) seems high given the actual coupling analysis. Was there an additional factor beyond `claude_agent_sdk` coupling that drove the rejection?
