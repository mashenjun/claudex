---
title: "Unified Response to Proposal Reviews: Modal + Spoon-bot Agent Sandbox"
date: 2026-02-08
reviews:
  - claude-notes/modal-spoonbot-sandbox-impl-proposal-review-claude.md
  - claude-notes/modal-spoonbot-sandbox-impl-proposal-review-ocode.md
proposal: claude-notes/modal-spoonbot-sandbox-impl-proposal.md
---

## Overview

Both reviewers independently concluded NOT_READY with overlapping blockers. After
careful consideration, I **agree with the majority of the feedback**. This response
consolidates my position on all blockers and concerns from both reviews, deduplicating
where they overlap.

## Blockers

### Abandon greenfield Go+Python architecture; extend Claudex instead

**AGREE.** (OCode B1 + B2, Claude B2 partially)

OCode's coupling analysis is correct: `claude_agent_sdk` dependency is confined to 4
replaceable files (~1,355 lines). The rest of Claudex (SandboxProvider, API routes, DB,
auth, frontend, Redis streaming, Celery workers, terminal, file browser) is fully
agent-agnostic and reusable.

The claim "Modal SDK has no Go equivalent" was factually wrong. But more importantly,
the question is moot -- we stay in Python and extend Claudex directly.

**Changes:**
- Reframe goal: "Add spoon-bot as alternative agent in Claudex with snapshot/resume"
- Eliminate Go backend, Python sidecar, gRPC bridge entirely
- Write new `SpoonBotTransport` + `SpoonBotStreamProcessor` + `SpoonBotAgentService`
  as parallel implementations alongside existing Claude ones
- This unlocks dual-agent support (Claude + spoon-bot) as a natural side effect

### Add Phase 0: Spoon-bot validation spike before any implementation

**AGREE.** (Claude B1, OCode B3)

Both reviewers flagged this independently. The event translation table (`agent.thinking`,
`agent.streaming`, `agent.tool_call`, etc.) was inferred from spoon-bot README and
general patterns, not from observed runtime behavior. Spoon-bot has 19 commits, 1 star,
and zero production usage.

**Changes:**
- Add Phase 0 (2-3 days) gating all subsequent work
- Scope: run Gateway locally, connect via WebSocket, capture actual event payloads,
  verify every event type, test confirmation protocol, pin to specific commit hash
- Deliverable: findings doc with actual vs documented event format, go/no-go decision
- Fallback: if Gateway doesn't work, evaluate CLI mode via PTY (changes Phase 2 but
  leaves other phases intact)
- If fundamentally incompatible, escalate for full re-scoping

### Fix terminal architecture contradiction and tunnel URL handling

**AGREE.** (Claude B2, OCode C4)

The architecture diagram shows `gRPC -> exec(pty)` but Phase 4 selects ttyd on port
8081. The `strings.Replace(":8080", ":8081")` code is wrong -- Modal tunnels are
domain-based, each port gets its own unique URL.

**Changes:**
- Commit to ttyd (Option A), update architecture diagram to match
- Declare both ports at creation: `encrypted_ports=[8080, 8081]`
- Store tunnel URLs separately: `tunnel_url` (gateway) + `terminal_tunnel_url` (ttyd)
- Use `sandbox.tunnels()[8081].url` directly -- no string manipulation
- Return both URLs in API responses

### Define gRPC/inter-process error handling (moot if staying in Claudex)

**AGREE in principle, largely moot.** (Claude B3)

Claude's review raised missing gRPC error handling (timeouts, retries, partial failure,
health checking). This was a valid gap for the Go+Python architecture. With the shift
to extending Claudex (no gRPC boundary), most of this is eliminated. However, the
underlying concern about error handling in critical paths remains valid -- see the
error handling concern below.

## Concerns

### Error handling gaps in critical paths

**AGREE.** (Claude B3 partial, OCode C2)

Happy-path-only design is insufficient for sandbox lifecycle operations.

**Changes -- add failure/rollback flows:**
- **CreateSandbox failure:** If healthcheck fails after sandbox creation, terminate
  orphaned sandbox and delete volume. Set chat status to `failed`. User retries.
- **Snapshot timeout:** If `snapshot_filesystem()` exceeds 55s, log failure, terminate
  sandbox, mark chat as `stopped_no_snapshot`. On resume, create fresh sandbox mounting
  Volume for file recovery. User loses rootfs changes (apt installs) but keeps files.
- **WebSocket disconnection:** Reconnect with exponential backoff (3 attempts,
  1s/2s/4s). If all fail, notify browser with error event and close cleanly. Sandbox
  stays running; user can refresh.

### WebSocket connection lifecycle missing

**AGREE.** (Claude C1)

**Changes:**
- Add `ConnectionManager` maintaining `chatID -> upstream WebSocket` map
- On browser reconnect: reuse existing upstream if alive, else re-dial
- On upstream drop: reconnect with backoff, refresh tunnel URL if needed
- Defer spoon-bot session management (`session.switch`) to post-MVP

### rsync scope clarification

**AGREE partially.** (Claude C2)

**Clarification:** Volume rsync is purely for offline file access (browsing files when
stopped). `snapshot_filesystem()` captures entire rootfs including `/home/user/` and
handles restore on resume. Volume is not used for restore.

**Changes:**
- Add explicit note: "Volume rsync is for offline file access only"
- Add degraded-mode fallback: if snapshot is lost (`Image.from_id()` fails), create
  fresh sandbox and copy `/persist/` to `/home/user/`. Loses packages, keeps files.

### Effort estimate revision

**AGREE.** (Claude C3, OCode C3)

Original 22-32 days was aggressive for greenfield. With Claudex-integration approach,
scope shrinks dramatically.

**Revised estimate: 14-18 days:**

| Phase | Scope | Days |
|-------|-------|------|
| Phase 0 | Validation spike | 2-3 |
| Phase 1 | SpoonBotTransport + Processor + Service | 4-5 |
| Phase 2 | Snapshot/resume lifecycle (new to Claudex) | 3-4 |
| Phase 3 | Volume-based offline file access | 2-3 |
| Phase 4 | Frontend agent selector + event rendering | 2-3 |
| Phase 5 | Configuration + polish | 1-2 |
| **Total** | | **14-18** |

### Tunnel URL stability

**AGREE.** (Claude C4)

**Changes:**
- Refresh-on-failure: when WebSocket dial fails, call `GetTunnelURL()` for fresh URL
- Periodic background refresh every 10 minutes per active chat
- Update DB on URL change

### Message history persistence missing

**AGREE.** (Claude C5)

**Changes:**
- Add `GET /api/v1/chats/{id}/messages` endpoint (paginated, ordered by created_at)
- Save user message on send, assistant on `agent.complete`, tool calls as `role=tool`
- Do not save streaming partials; only final aggregated result
- Page refresh: load history via GET, then open WebSocket for live messages

## Questions for Author -- Consolidated Answers

**Has spoon-bot Gateway been tested locally?**
No. The entire integration is based on reading source code. This is why Phase 0 is
mandatory and gates all work.

**Is dual-agent support (Claude + spoon-bot) desirable?**
Yes. This is a key advantage of the Claudex-integration approach. Users can choose
their agent per chat.

**Single or multiple concurrent chats per user?**
Single-active-chat for MVP. DB schema supports multiple; concurrent sandbox execution
adds Modal cost management complexity deferred to post-MVP.

**Is the Go language choice driven by team preference?**
Moot. With the revised approach, we stay in Python and extend Claudex. Python's asyncio
handles the WebSocket concurrency needed (tens of concurrent users).

**llm_api_key in plaintext -- acceptable for MVP?**
Yes. PostgreSQL column-level encryption is sufficient. Secrets manager deferred to
multi-tenant/production deployment.

**What drove the Approach 1 rejection beyond coupling?**
Nothing. The rejection was based solely on overstated coupling analysis. OCode's
decomposition showing agent-agnostic infrastructure is correct.

**Volume rsync purpose?**
Offline file access only. `snapshot_filesystem()` handles restore.

**Preference between chi and echo?**
Moot -- no Go backend.

## Summary of Revised Proposal

| Original | Revised |
|----------|---------|
| Greenfield Go+Python platform | Extend existing Claudex (Python) |
| Go backend + Python sidecar + gRPC | New Python files within Claudex |
| 22-32 days, 6 phases | 14-18 days, 5 phases + validation spike |
| Single agent (spoon-bot only) | Dual agent (Claude + spoon-bot) |
| Unverified spoon-bot events | Phase 0 validation spike gates all work |
| Happy-path only | Failure/rollback flows for critical paths |
| Incorrect ttyd tunnel URL handling | Correct per-port tunnel URL resolution |
| No message history API | Full persistence + retrieval design |

**Next step:** Revise the proposal document to reflect these changes and resubmit.