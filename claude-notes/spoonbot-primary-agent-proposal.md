---
title: Spoon-bot as Primary Agent in Claudex
status: draft
created: 2026-02-07
last_updated: 2026-02-07
open_questions: 4
blocked_by: ""
---

> **STATUS: DRAFT**
> Initial draft, not ready for review

## Summary

Replace Claude as the primary AI agent in claudex with spoon-bot
(https://github.com/XSpoonAi/spoon-bot), enabling autonomous task execution,
Web3 capabilities, and multi-provider LLM support through claudex's existing
UI and sandbox infrastructure.

## Context

Claudex is a self-hosted Claude Code UI tightly coupled to the Claude CLI
binary via `claude-agent-sdk`. The entire execution pipeline -- command
building, streaming, message parsing, tool handling -- is Claude-specific.
Spoon-bot is a Python 3.12+ local-first AI agent framework with three modes
(Agent, Interactive, Gateway) and its own tool hierarchy, memory system, and
MCP support.

This proposal addresses making spoon-bot the primary agent, not a secondary
tool under Claude's orchestration.

## Architecture: Current Claude Coupling Points

7 hardcoded coupling points identified in claudex:

| # | Component | Location | Coupling |
|---|-----------|----------|----------|
| 1 | CLI command building | `transports/base.py:162-262` | 40+ lines of Claude CLI flags |
| 2 | Stream JSON parsing | `transports/base.py:287-363` | Expects Claude's NDJSON format |
| 3 | Message type imports | `streaming/processor.py` | `TextBlock`, `ToolUseBlock`, `ThinkingBlock` from `claude_agent_sdk` |
| 4 | Tool call processing | `tool_handler.py` | Claude SDK `ToolUseBlock` objects |
| 5 | Permission modes | `claude_agent.py:53-57` | Claude CLI permission flags |
| 6 | System prompt presets | `claude_agent.py:511-514` | `"preset": "claude_code"` |
| 7 | Model/thinking tokens | `claude_agent.py:539-540` | Claude-specific `max_thinking_tokens` |

Low-coupling components (reusable as-is):

- API routes (`backend/app/api/`) -- generic request/response
- Database models (`backend/app/models/`) -- generic storage
- Frontend chat UI (`frontend/src/components/chat/`) -- renders stream events
- Sandbox lifecycle (`sandbox.py`) -- container management
- MCP server configs (`UserSettings.custom_mcps`) -- generic MCP support

## Options Considered

### Option A: Abstract Agent Backend (Interface Layer)

Create a generic `AgentService` interface, implement `ClaudeAgentService` and
`SpoonBotAgentService` side by side. Users select per chat.

- Pros: Supports both agents, clean separation, future-proof
- Cons: Highest effort, must maintain two backends, UI complexity for agent selection

### Option B: Direct Replacement (Fork + Rewrite)

Replace all Claude-specific code with spoon-bot equivalents. Drop Claude support.

- Pros: Simplest architecture, no abstraction overhead
- Cons: Loses Claude support entirely, large rewrite, breaking change

### Option C: Gateway Mode Proxy

Run spoon-bot in Gateway mode (REST/WebSocket). Build a thin translation
layer in claudex that converts between claudex's stream event format and
spoon-bot's Gateway API.

- Pros: Minimal changes to claudex internals, spoon-bot runs independently
- Cons: Extra network hop, session management complexity, dual process lifecycle

## Recommendation: Option C (Gateway Mode Proxy)

Option C is recommended because:

1. **Least invasive** -- claudex internals stay mostly intact
2. **Spoon-bot runs natively** -- no need to adapt its internals to Claude's format
3. **Decoupled lifecycle** -- spoon-bot upgrades don't break claudex
4. **Proven pattern** -- spoon-bot already has Gateway mode (REST/WebSocket)

Option A is the long-term ideal but premature without validating that spoon-bot
works well as a primary agent first. Option B burns bridges with Claude support.

## Implementation Plan

### Phase 1: SpoonBot Gateway Transport

**Goal**: Replace Claude CLI execution with spoon-bot Gateway API calls.

Files to modify/create:

| File | Action | Purpose |
|------|--------|---------|
| `backend/app/services/transports/spoonbot.py` | Create | New transport: WebSocket client to spoon-bot Gateway |
| `backend/app/services/transports/base.py` | Modify | Extract generic interface from `BaseSandboxTransport` |
| `backend/app/services/spoonbot_agent.py` | Create | `SpoonBotAgentService` -- builds Gateway requests, maps options |
| `backend/app/services/streaming/spoonbot_adapter.py` | Create | Translate spoon-bot responses to claudex `StreamEvent` format |

Key work:
- Implement WebSocket client connecting to `ws://spoonbot:8000/ws`
- Map spoon-bot's message format to claudex's `StreamEvent` types
- Handle spoon-bot tool use responses (map to `ToolUseBlock` equivalent)
- Implement keepalive and reconnection logic

### Phase 2: Stream Event Translation

**Goal**: Make spoon-bot output render correctly in claudex's frontend.

Claudex frontend expects these stream event types:

| Stream Event | Claude Source | Spoon-bot Equivalent |
|-------------|--------------|---------------------|
| `assistant_text` | `TextBlock` | Text output from agent |
| `tool_use_start` | `ToolUseBlock` | Tool invocation event |
| `tool_result` | `ToolResultBlock` | Tool execution result |
| `thinking` | `ThinkingBlock` | Planning/reasoning output (if exposed) |
| `error` | `ErrorEvent` | Error responses |

Files to modify:

| File | Action | Purpose |
|------|--------|---------|
| `backend/app/services/streaming/processor.py` | Modify | Accept spoon-bot adapter output alongside Claude SDK types |
| `backend/app/services/tool_handler.py` | Modify | Handle spoon-bot tool format |

### Phase 3: Sandbox + Lifecycle

**Goal**: Run spoon-bot alongside or instead of Claude CLI in the sandbox.

| File | Action | Purpose |
|------|--------|---------|
| `sandbox/docker/Dockerfile` | Modify | Install Python 3.12 + spoon-bot |
| `backend/app/services/sandbox.py` | Modify | Start spoon-bot Gateway on sandbox init |
| `backend/app/models/db_models/user.py` | Modify | Add `agent_backend` field to `UserSettings` |
| `backend/alembic/versions/` | Create | Migration for new settings field |

Sandbox init flow change:
```
Current:  create container -> copy resources -> run Claude CLI per message
Proposed: create container -> copy resources -> start spoon-bot gateway
          -> send messages via WebSocket per user request
```

### Phase 4: Configuration + UI

**Goal**: Let users configure spoon-bot settings.

| File | Action | Purpose |
|------|--------|---------|
| `frontend/src/components/settings/tabs/` | Create | `SpoonBotSettingsTab.tsx` -- API keys, model selection |
| `backend/app/api/endpoints/settings.py` | Modify | Handle spoon-bot config fields |
| `backend/app/models/schemas/settings.py` | Modify | Add spoon-bot config schema |

Config needed for spoon-bot:
- LLM provider + API key (Anthropic, OpenAI, DeepSeek, etc.)
- Agent mode preferences (autonomous level, memory settings)
- Workspace path configuration
- MCP servers to load

## Key Risks

| Risk | Impact | Mitigation |
|------|--------|------------|
| Spoon-bot Gateway API instability | Stream breaks, lost messages | Implement reconnection + message buffering |
| Python 3.12 upgrade breaks sandbox | All sandbox tools affected | Test thoroughly; use pyenv for isolation |
| Spoon-bot message format undocumented | Adapter breaks on updates | Pin spoon-bot version; add integration tests |
| Memory system not portable | Lose conversation history on sandbox restart | Mount persistent volume for spoon-bot workspace |
| Spoon-bot early-stage (Feb 2026) | Breaking API changes | Pin version, monitor releases |

## Spoon-bot Capabilities Gained vs Lost

| Capability | Available? | Notes |
|-----------|-----------|-------|
| Multi-LLM support | Yes | Anthropic, OpenAI, DeepSeek, Gemini, OpenRouter |
| Autonomous task execution | Yes | Agent mode via Gateway |
| Web3/blockchain tools | Yes | Via spoon-toolkit extension |
| Four-layer memory | Partial | File-based + short-term work; Mem0 needs external service |
| MCP tool consumption | Yes | Spoon-bot can use MCP servers inside sandbox |
| Custom skills | Yes | Markdown scripts in workspace/skills/ |
| Claude Code features | No | Permission modes, thinking blocks, claude-specific tools lost |
| Existing claudex agents | No | Markdown agents are Claude-specific prompts |

## Open Questions (Pending Decision)

### Pending

- [ ] What is spoon-bot's Gateway WebSocket message format? (need to read source)
- [ ] Does spoon-bot support streaming output or only complete responses?
- [ ] Can spoon-bot's memory persist across sandbox container restarts?
- [ ] Should we support both Claude and spoon-bot simultaneously (Option A) or
      start with spoon-bot only (Option C leading to A)?

## Next Steps

1. Clone spoon-bot repo locally and study Gateway mode implementation
2. Document spoon-bot's WebSocket message format and event types
3. Prototype `SpoonBotSandboxTransport` with hardcoded Gateway URL
4. Validate stream event translation with a simple text-only chat
5. Decide on Phase 1 scope: text-only first, or include tool use

## Changelog

| Date | Change |
|------|--------|
| 2026-02-07 | Initial draft from team investigation |
