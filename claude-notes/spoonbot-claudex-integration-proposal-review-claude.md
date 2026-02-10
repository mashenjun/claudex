---
title: Review of spoonbot-claudex-integration-proposal
reviewed: 2026-02-08
proposal: claude-notes/spoonbot-claudex-integration-proposal.md
verdict: NOT_READY
blockers: 2
concerns: 5
---

## Verdict

NOT_READY - Technically sound architecture with verified coupling analysis,
but missing error handling design and understated SDK import surface create
implementation risk.

## Strengths

- Verified Gateway API at specific commit (e8d4868) -- no open questions
- Event translation mapping is complete with all 7 event types documented
- "Parallel files" pattern minimizes risk to existing Claude users
- Correctly identified 3 hidden coupling points (StreamContext typing,
  QueueInjector, ContextUsageTracker) that earlier proposals missed
- Confirmation flow reuse via existing PermissionManager is elegant
- Dual-agent support is a genuine product advantage for evaluation phase
- Phase 0 validation spike is wisely mandated before any implementation

## Review Summary

| Dimension | Status | Action Required |
|-----------|--------|-----------------|
| Problem Understanding | OK | - |
| Completeness | CONCERN | Missing error scenarios, test plan |
| Technical Approach | OK | - |
| Assumptions & Risks | BLOCKER | SDK import count understated; transport files omitted |
| Scope Appropriateness | CONCERN | Estimate excludes tests, CI, observability |
| Workload Size | CONCERN | Achievable but underestimated by 3-5 days |
| Implementation Readiness | BLOCKER | WebSocket lifecycle undefined for edge cases |
| Open Questions | CONCERN | 2 new questions surfaced during review |

## Blockers (Must Fix)

### Assumptions & Risks: SDK Import Surface Understated

- **Issue**: Section 2 claims `claude_agent_sdk` imports exist in 4 files
  (`ClaudeAgentService`, `BaseSandboxTransport`, `StreamProcessor`,
  `ToolHandler`). Codebase verification found **7 files** with SDK imports.
  The 3 missing files are transport implementations:
  - `transports/modal.py:9-10` (CLIConnectionError, ProcessError,
    ClaudeAgentOptions)
  - `transports/docker.py:10-11` (same)
  - `transports/e2b.py:7-8` (same)
- **Location**: Section 2, coupling table
- **Impact**: The proposal claims "we don't modify those files" but
  `BaseSandboxTransport` and its 3 subclasses share SDK types
  (`ClaudeAgentOptions`). If spoon-bot needs transport-level changes
  later (e.g., sandbox exec for health checks), these coupling points
  matter. The proposal's narrative that spoon-bot "doesn't use transports"
  may hold for MVP but should be explicitly documented as a boundary
  assumption.
- **Suggestion**: Update the coupling table to list all 7 files. Add a row
  for each transport implementation. Explicitly state: "SpoonBotAgentService
  bypasses the transport layer entirely -- it manages its own WebSocket
  connection. The transport files are Claude-only and untouched."

### Implementation Readiness: WebSocket Lifecycle Gaps

- **Issue**: Section 6a describes opening a new WebSocket per
  `get_ai_stream()` call, but doesn't define behavior for these scenarios:
  1. **Gateway not yet ready**: The proposal mentions polling `/ready` with
     30s timeout, but what happens if Gateway never becomes ready? Is the
     sandbox torn down? Error returned to user?
  2. **Mid-stream disconnection**: Section 11 mentions "3 retries +
     exponential backoff" but doesn't specify: retry from scratch (re-send
     message) or resume (if spoon-bot supports it)? What does the user see
     during retry?
  3. **Concurrent messages**: What if user sends message 2 while message 1
     is still streaming? Claude handles this via QueueInjector, but the
     proposal disables QueueInjector for spoon-bot
     (`get_active_transport() -> None`). Is the second message queued,
     rejected, or does it open a second WebSocket?
  4. **Cancellation**: `cancel_active_stream()` says "Send chat.cancel via
     WebSocket if connection open" but doesn't specify what happens to the
     Celery task, Redis stream, or frontend state if cancel is sent
     mid-tool-execution.
- **Location**: Sections 6a, 10, 11
- **Suggestion**: Add a "WebSocket Lifecycle" subsection covering: startup
  failure, mid-stream disconnect recovery, concurrent message handling,
  and cancellation semantics. These don't need full implementation detail
  but need defined behavior (what the user sees).

## Concerns (Should Fix)

### Completeness: No Test Plan

- **Issue**: The proposal defines implementation phases but includes no test
  strategy. What integration tests verify the adapter? How do you test
  against a running spoon-bot Gateway in CI? The Phase 0 spike captures
  event payloads manually, but there's no plan to codify those as
  automated regression tests.
- **Location**: Section 13 (all phases)
- **Suggestion**: Add a testing section: (1) unit tests for
  `SpoonBotAdapter.translate()` with captured payloads from Phase 0,
  (2) integration test strategy (mock Gateway? real container?),
  (3) CI changes needed. Estimate 2-3 days additional.

### Scope Appropriateness: Estimate Excludes Real Costs

- **Issue**: "~550 lines, 11-15 days" omits: tests, CI pipeline changes,
  monitoring/logging for the spoon-bot path, user documentation on
  feature differences (Section 12), and the `AgentService` Protocol
  class that the debate concluded should be in Phase 1.
- **Location**: Section 13, effort comparison in Section 2
- **Suggestion**: Revised estimate should be 15-20 days including tests
  (2-3 days), Protocol class (0.5 day), observability (1 day), and
  documentation (0.5 day).

### Technical Approach: Duck-Typing Without Protocol

- **Issue**: Section 10 explicitly defers an `AgentService` ABC: "Extract
  an ABC later if a third agent backend appears." But the orchestrator
  at `orchestrator.py:47` types `StreamContext.ai_service` as
  `ClaudeAgentService`. Passing `SpoonBotAgentService` without a shared
  Protocol means mypy/pyright will flag type errors. The debate concluded
  a Protocol belongs in Phase 1.
- **Location**: Section 10 ("No abstract base class (yet)")
- **Suggestion**: Add a minimal `AgentServiceProtocol` in Phase 1:
  ```python
  class AgentServiceProtocol(Protocol):
      async def get_ai_stream(...) -> AsyncIterator[StreamEvent]: ...
      def get_total_cost_usd(self) -> float: ...
      def get_active_transport(self) -> Any | None: ...
      def cancel_active_stream(self) -> None: ...
  ```
  Update `StreamContext.ai_service` type annotation to use it.

### Completeness: Sandbox Image Bloat for Claude-Only Users

- **Issue**: Section 7c installs spoon-bot in the base sandbox Dockerfile.
  Every sandbox (including Claude-only chats) pays the image size cost
  of Python spoon-bot + its dependencies (langgraph, FastAPI, uvicorn,
  spoon-ai-sdk). The sandbox already installs Node.js + Claude CLI +
  OpenVSCode + Chromium + Python 3.11.
- **Location**: Section 7c
- **Suggestion**: Either (a) accept the bloat for MVP and document it as
  a known tradeoff, or (b) use conditional image variants
  (SPOONBOT_ENABLED build arg). Option (a) is fine for MVP if stated
  explicitly.

### Open Questions: New Questions Surfaced

- **Issue**: Two questions emerged during review that the proposal doesn't
  address:
  1. **Python version conflict**: Sandbox Dockerfile installs Python 3.11
     (`sandbox/docker/Dockerfile:45`). Spoon-bot requires Python 3.12+.
     Does `pip install spoon-bot` into a 3.11 environment work, or does
     the Dockerfile need a Python 3.12 upgrade? This could affect other
     sandbox tools.
  2. **Session persistence across sandbox restarts**: The proposal maps
     `session_key = str(chat_id)` for spoon-bot memory isolation. But
     spoon-bot stores memory in `~/.spoon-bot/workspace/memory/`. When
     a sandbox is checkpointed/restored (Modal snapshot), does spoon-bot's
     file-based memory survive? Is the workspace directory on a persisted
     volume?
- **Location**: Sections 7c, 10
- **Suggestion**: Verify Python 3.12 compatibility during Phase 0 spike.
  Add memory persistence to the sandbox lifecycle design.

## Questions for Author

- Is the Python 3.11 -> 3.12 upgrade scoped into the Dockerfile changes,
  or assumed to be a non-issue? This could cascade to other sandbox tools
  (anthropic-bridge, etc.).
- The orchestrator dispatch (Section 7a) shows `user_settings.agent_backend`
  -- where is this field populated? Is it per-user or per-chat? Section 7d
  adds it to `user_settings` table, but the goal (Section 1) says "users
  select agent per chat." These contradict -- should `agent_backend` be on
  the chat model instead?
- For the `agent.tool_call` -> `tool_started` mapping: spoon-bot's tool
  names (e.g., `shell`, `read_file`, `write_file`) differ from Claude's
  tool names (e.g., `Bash`, `Read`, `Write`). Does the frontend tool
  registry (`registry.tsx:39-52`) need new entries, or will all spoon-bot
  tools fall through to the generic `MCPTool` component?
