---
title: "Spoon-bot Integration in Claudex via Gateway Proxy"
status: ready
created: 2026-02-08
updated: 2026-02-08
spoonbot_commit: e8d4868
mvp_provider: modal
decisions:
  python_upgrade: "3.11 -> 3.12 globally in sandbox image"
  gateway_port: 8686
  agent_selection: "per-user global default (user_settings.agent_backend)"
  phase0_spike: "skipped (trust spoon-bot Gateway works as documented)"
  sandbox_bloat: "accepted for MVP"
reviewed_by:
  - claude (spoonbot-claudex-integration-proposal-review-claude.md)
  - ocode (spoonbot-claudex-integration-proposal-review-ocode.md)
---

## 1. Goal

Add spoon-bot as an alternative AI agent backend in Claudex. Users select
their preferred agent globally in Settings (Claude or spoon-bot). All
existing infrastructure (auth, DB, file browser, terminal, VS Code, VNC,
sandbox providers) stays untouched.

**MVP scope**: Modal sandbox provider only.

## 2. Why Modify Claudex (Not Greenfield)

A previous proposal recommended building a separate Go+Python application
(22-32 days). Code inspection reveals this is unnecessary:

| Layer | claude_agent_sdk imports | Reusable? |
|-------|--------------------------|-----------|
| SandboxProvider (base + Modal/Docker/E2B) | Zero | Yes |
| API routes, DB models, auth, migrations | Zero | Yes |
| Frontend (chat, terminal, files, VS Code) | Zero | Yes |
| Redis streaming, Celery, SSE endpoint | Zero | Yes |
| Terminal WebSocket | Zero | Yes |
| `ClaudeAgentService` | 6 imports | **Replace** (new file) |
| `BaseSandboxTransport` | 4 imports | **Leave alone** |
| `transports/modal.py` | 3 imports | **Leave alone** |
| `transports/docker.py` | 3 imports | **Leave alone** |
| `transports/e2b.py` | 2 imports | **Leave alone** |
| `StreamProcessor` | 8 imports | **Leave alone** |
| `ToolHandler` | 1 import | **Leave alone** |

SpoonBotAgentService bypasses the transport layer entirely -- it manages
its own WebSocket connection. The transport files are Claude-only and
untouched.

**Effort comparison:**

| Approach | New code | Modified code | Days |
|----------|----------|---------------|------|
| Greenfield (Go+Python+React) | ~7,000 lines | 0 | 22-32 |
| Modify Claudex (this proposal) | ~600 lines | ~150 lines | 12-16 |

## 3. Architecture: How It Works

### Current Claude flow:
```
Celery -> ClaudeAgentService.get_ai_stream()
  -> BaseSandboxTransport.connect() -> exec "claude --stream-json ..."
  -> ClaudeSDKClient.receive_response() -> SDK message types
  -> StreamProcessor.emit_events_for_message() -> StreamEvent
  -> Redis Stream -> SSE -> Frontend
```

### New spoon-bot flow (parallel, not replacing):
```
Celery -> SpoonBotAgentService.get_ai_stream()
  -> Connect to spoon-bot Gateway inside sandbox (port 8686)
  -> WebSocket connect to ws://{tunnel_url}/v1/ws
  -> Send {"method": "chat.send", "params": {"message": "..."}}
  -> SpoonBotAdapter.translate() -> StreamEvent
  -> Redis Stream -> SSE -> Frontend    (same from here down)
```

The orchestrator picks which AgentService to use based on user settings.
Everything downstream (Redis, SSE, frontend rendering) is identical.

### Component diagram:
```
                    +-----------------------+
                    | StreamOrchestrator    |  (NO CHANGES)
                    | process_stream()      |
                    +----------+------------+
                               |
              agent_type == ?  |
              +----------------+----------------+
              |                                 |
   +----------v-----------+        +------------v-----------+
   | ClaudeAgentService   |        | SpoonBotAgentService   |
   | (existing, untouched)|        | (NEW ~300 lines)       |
   +----------+-----------+        +------------+-----------+
              |                                 |
   +----------v-----------+        +------------v-----------+
   | BaseSandboxTransport |        | WebSocket client       |
   | -> exec claude CLI   |        | -> spoon-bot Gateway   |
   +----------+-----------+        | -> SpoonBotAdapter     |
              |                    +------------+-----------+
   +----------v-----------+                     |
   | StreamProcessor      |        +------------v-----------+
   | (claude SDK types)   |        | SpoonBotAdapter        |
   +----------+-----------+        | (NEW ~150 lines)       |
              |                    +------------+-----------+
              +----------------+----------------+
                               |
                    +----------v------------+
                    | StreamEvent           |  (SAME TYPE)
                    | -> Redis -> SSE       |  (NO CHANGES)
                    | -> Frontend           |  (NO CHANGES)
                    +-----------------------+
```

## 4. Spoon-bot Gateway API (Verified)

All data below verified against spoon-bot source at commit `e8d4868`.

### WebSocket protocol

**Endpoint**: `WS /v1/ws?api_key=<key>`

**Client -> Server**:
```json
{
  "id": "msg_123",
  "type": "request",
  "method": "chat.send",
  "params": {"message": "Hello!", "session_key": "chat-uuid-here"}
}
```

**Server events (ServerEvent enum)**:

| Event | Data | Maps to Claudex |
|-------|------|-----------------|
| `agent.thinking` | `{status: "processing"}` | `assistant_thinking` |
| `agent.streaming` | `{delta: "text chunk"}` | `assistant_text` |
| `agent.tool_call` | `{tool, arguments}` | `tool_started` |
| `agent.tool_result` | `{tool, result, success}` | `tool_completed` / `tool_failed` |
| `agent.complete` | `{content}` | (end stream) |
| `agent.error` | `{message}` | publish_error |
| `agent.cancelled` | `{}` | publish_complete(cancelled) |
| `confirm.request` | `{request_id, tool_name, risk_level, timeout_seconds}` | `permission_request` |

**Health**: `GET /health` (200 = healthy), `GET /ready` (checks agent init)
**Gateway port**: 8686 (dedicated, excluded from preview)

### Starting the Gateway

The Gateway is started via uvicorn factory, NOT via `spoon-bot gateway` CLI
(which starts the ChannelManager, not the HTTP/WS server):

```bash
uvicorn spoon_bot.gateway.server:create_app --factory --host 0.0.0.0 --port 8686
```

### Confirmation flow

```
spoon-bot sends: {"event": "confirm.request", "data": {"request_id": "cfm_xxx", "tool_name": "shell", ...}}
  -> Adapter emits: {"type": "permission_request", "request_id": "cfm_xxx", "tool_name": "shell", ...}
  -> Frontend shows permission dialog (existing UI, no changes)
  -> User clicks approve/deny
  -> Backend receives via existing PermissionManager Redis pub/sub
  -> Adapter sends to spoon-bot: {"method": "confirm.respond", "params": {"request_id": "cfm_xxx", "approved": true}}
```

Reuses Claudex's existing `PermissionManager` with zero modifications.

## 5. Event Translation (SpoonBotAdapter)

### Complete mapping:

| Spoon-bot event | Claudex StreamEvent | Field mapping |
|-----------------|---------------------|---------------|
| `agent.streaming` | `{"type": "assistant_text", "text": delta}` | `data.delta` -> `text` |
| `agent.thinking` | `{"type": "assistant_thinking", "thinking": "Processing..."}` | Synthetic text (spoon-bot only sends status, not content) |
| `agent.tool_call` | `{"type": "tool_started", "tool": {...}}` | `data.tool` -> `tool.name`, `data.arguments` -> `tool.input`, generate UUID for `tool.id` |
| `agent.tool_result` | `{"type": "tool_completed/tool_failed", "tool": {...}}` | `data.success` determines type, `data.result` -> `tool.result` |
| `agent.error` | (publish_error) | `data.message` -> error string |
| `agent.complete` | (signal stream end) | Triggers `publish_complete()` |
| `agent.cancelled` | (publish_complete with cancelled status) | |
| `confirm.request` | `{"type": "permission_request", ...}` | `data.request_id`, `data.tool_name`, `data.description` -> `tool_input` |

### Tool ID tracking

Spoon-bot doesn't provide tool IDs. The adapter maintains a per-tool-name
FIFO queue of generated UUIDs so `tool_started` and `tool_completed` events
can be correlated even when the same tool (e.g. `shell`) is called multiple
times in one turn. Push UUID on `tool_call`, pop on `tool_result`. Reset
per message.

## 6. Files to Create

### 6a. `backend/app/services/spoonbot_agent.py` (~300 lines)

```python
class SpoonBotAgentService:
    """Agent service that connects to spoon-bot Gateway via WebSocket."""

    async def get_ai_stream(
        self, chat_id, sandbox_id, sandbox_provider, prompt, settings, ...
    ) -> AsyncIterator[StreamEvent]:
        """
        1. Get tunnel URL for port 8686 from Modal: tunnels[8686].url
        2. Check Gateway readiness (GET /ready via tunnel, 30s timeout)
        3. Open WebSocket to ws://{tunnel}/v1/ws?api_key=...
        4. Send chat.send request with message and session_key=chat_id
        5. Receive events, translate via SpoonBotAdapter, yield StreamEvent
        6. Handle confirm.request by emitting permission_request and
           awaiting response via PermissionManager
        7. Close WebSocket when agent.complete received
        """

    def get_total_cost_usd(self) -> float:
        return 0.0  # spoon-bot doesn't report cost

    def get_active_transport(self):
        return None  # disables QueueInjector (not applicable)

    def cancel_active_stream(self):
        # Send chat.cancel via WebSocket if connection open
        ...
```

Key design decisions:
- New WebSocket connection per `get_ai_stream()` call (matches Claude
  pattern of new transport per message)
- Session key = `str(chat_id)` for 1:1 chat isolation
- Uses `aiohttp.ClientSession` for WebSocket client (already a dependency)
- Gateway URL: `sandbox_provider.tunnels[8686].url` (Modal-specific for MVP)

### 6c. `backend/app/services/streaming/agent_protocol.py` (~15 lines)

```python
from typing import Any, AsyncIterator, Protocol

class AgentServiceProtocol(Protocol):
    async def get_ai_stream(self, ...) -> AsyncIterator[StreamEvent]: ...
    def get_total_cost_usd(self) -> float: ...
    def get_active_transport(self) -> Any | None: ...
    def cancel_active_stream(self) -> None: ...
```

Update `StreamContext.ai_service` type annotation from `ClaudeAgentService`
to `AgentServiceProtocol`. Both `ClaudeAgentService` and
`SpoonBotAgentService` satisfy it without inheriting anything.

### 6d. WebSocket Lifecycle

| Scenario | Behavior |
|----------|----------|
| Gateway not ready after 30s | Return error to user: "Spoon-bot Gateway failed to start". Sandbox stays alive for retry. |
| Mid-stream WebSocket disconnect | Retry from scratch (re-send message) up to 3 times with exponential backoff (1s, 2s, 4s). User sees "Reconnecting..." status event. |
| Concurrent messages | Celery queues at task level. Second message waits for first to finish. No parallel WebSocket connections. |
| User cancels mid-stream | Send `chat.cancel` via WebSocket, close connection, publish `complete(cancelled)` to Redis. Celery task exits cleanly. |
| Gateway crashes permanently | After 3 retries fail, publish error to Redis: "Spoon-bot agent stopped responding". User can retry manually. |

### 6b. `backend/app/services/streaming/spoonbot_adapter.py` (~150 lines)

```python
class SpoonBotAdapter:
    """Translates spoon-bot Gateway events to Claudex StreamEvent format."""

    def __init__(self):
        self._tool_id_queues: dict[str, list[str]] = {}  # tool_name -> [uuid, ...]

    def translate(self, event: dict) -> StreamEvent | None:
        """Map a single spoon-bot event to a StreamEvent or None (skip)."""
        event_type = event.get("event", "")
        data = event.get("data", {})

        match event_type:
            case "agent.streaming":
                return {"type": "assistant_text", "text": data.get("delta", "")}
            case "agent.thinking":
                return {"type": "assistant_thinking", "thinking": "Processing..."}
            case "agent.tool_call":
                tool_id = str(uuid4())
                self._tool_id_queues.setdefault(data["tool"], []).append(tool_id)
                return {"type": "tool_started", "tool": {
                    "id": tool_id,
                    "name": data["tool"],
                    "title": data["tool"],
                    "status": "started",
                    "input": data.get("arguments"),
                }}
            case "agent.tool_result":
                queue = self._tool_id_queues.get(data["tool"], [])
                tool_id = queue.pop(0) if queue else str(uuid4())
                status = "completed" if data.get("success") else "failed"
                return {"type": f"tool_{status}", "tool": {
                    "id": tool_id,
                    "name": data["tool"],
                    "title": data["tool"],
                    "status": status,
                    "result": data.get("result"),
                    "error": data.get("error"),
                }}
            case "agent.error" | "agent.complete" | "agent.cancelled":
                return None  # handled in agent service, not via StreamEvent
            case _:
                return None  # ignore unknown events
```

## 7. Files to Modify

### 7a. `streaming/orchestrator.py` (~15 lines changed)

**Single dispatch point** at `run_chat_stream()` (line ~499):

```python
# BEFORE (current):
ai_service = ClaudeAgentService(session_factory=db_session_factory)

# AFTER:
agent_backend = user_settings.agent_backend or "claude"
if agent_backend == "spoonbot":
    ai_service = SpoonBotAgentService(session_factory=db_session_factory)
else:
    ai_service = ClaudeAgentService(session_factory=db_session_factory)
```

Also at line ~531-538, skip `context_usage_trigger` for spoon-bot:
```python
context_usage_trigger = None
if agent_backend != "spoonbot":
    context_usage_trigger = fetch_context_token_usage.delay
```

### 7b. `sandbox.py` -- `initialize_sandbox()` (~20 lines added)

Start spoon-bot Gateway via uvicorn when agent_backend is "spoonbot":

```python
async def initialize_sandbox(self, ...):
    # ... existing parallel init tasks ...

    if agent_backend == "spoonbot":
        # Start spoon-bot Gateway as background process via uvicorn
        await self.provider.execute_command(
            sandbox_id,
            (
                "uvicorn spoon_bot.gateway.server:create_app"
                " --factory --host 0.0.0.0 --port 8686"
                " >> /tmp/spoonbot-gateway.log 2>&1"
            ),
            background=True,
            envs={
                "GATEWAY_API_KEY": gateway_api_key,
                "GATEWAY_AUTH_REQUIRED": "true",
                "SPOON_BOT_DEFAULT_PROVIDER": spoonbot_provider,
                "SPOON_BOT_DEFAULT_MODEL": spoonbot_model,
                "SPOON_BOT_WORKSPACE_PATH": "/home/user",
            },
            timeout=10,
        )
        # Wait for readiness (poll GET /ready)
        await self._wait_for_spoonbot_ready(sandbox_id, timeout=30)
    else:
        # Existing Claude setup
        await self._setup_claude_config(...)
        await self._copy_all_resources_to_sandbox(...)
```

Gateway startup is idempotent: `_wait_for_spoonbot_ready()` checks if
`/ready` returns 200 before starting. If already running, skip start.

### 7c. Sandbox Dockerfile -- Python 3.12 + spoon-bot

```dockerfile
# CHANGE: Upgrade from python3.11 to python3.12
RUN apt-get install -y python3.12 python3.12-venv python3.12-dev \
    && update-alternatives --install /usr/bin/python3 python3 /usr/bin/python3.12 1 \
    && update-alternatives --install /usr/bin/python python /usr/bin/python3.12 1 \
    && curl -sS https://bootstrap.pypa.io/get-pip.py | python3.12

# ADD: Install spoon-bot (pinned to verified commit)
RUN pip install --no-cache-dir \
    "spoon-bot @ git+https://github.com/XSpoonAi/spoon-bot.git@e8d4868"
```

Also update `EXPOSE` line to include port 8686:
```dockerfile
EXPOSE 3000 3001 5000 5900 6080 8000 8080 8686 8765 5173 4200 8888 4321 3030 5500 1234 4000
```

**Known tradeoff**: spoon-bot + deps add ~200MB to the sandbox image even
for Claude-only users. Accepted for MVP; revisit with conditional build
arg (`SPOONBOT_ENABLED`) later.

### 7d. `backend/app/constants.py` -- Port reservation

```python
# Add 8686 to DOCKER_AVAILABLE_PORTS
DOCKER_AVAILABLE_PORTS: Final[list[int]] = [
    3000, 3001, 5000, 5900, 6080, 8000, 8080,
    8686,  # spoon-bot Gateway (internal)
    8765, 5173, 4200, 8888, 4321, 3030, 5500, 1234, 4000,
]

# Add 8686 to EXCLUDED_PREVIEW_PORTS (hide from user preview panel)
EXCLUDED_PREVIEW_PORTS: Final[set[int]] = {
    22, 3456, 4040, 49982, 49983,
    VNC_PORT, VNC_WEBSOCKET_PORT, OPENVSCODE_PORT, CHROME_DEVTOOLS_PORT,
    8686,  # spoon-bot Gateway
}

# Add constant
SPOONBOT_GATEWAY_PORT: Final[int] = 8686
```

### 7e. Database migration -- `agent_backend` field

```sql
-- Add to user_settings table (per-user global default)
ALTER TABLE user_settings
ADD COLUMN agent_backend VARCHAR(16) NOT NULL DEFAULT 'claude';
```

```python
# user.py (UserSettings model)
agent_backend: Mapped[str] = mapped_column(
    String(16), default="claude", server_default="claude", nullable=False
)
```

### 7f. Frontend -- Agent selector in settings (~50 lines)

Add a radio/select in the provider settings tab:
- "Claude" (default)
- "Spoon-bot"

When spoon-bot is selected, show spoon-bot-specific config fields:
- LLM provider dropdown (Anthropic/OpenAI/DeepSeek/Gemini/OpenRouter)
- LLM API key
- Model name

### 7g. Gateway security -- API key generation

Generate a random API key per sandbox, inject as `GATEWAY_API_KEY` env var
when starting the Gateway. Store alongside `sandbox_id` so
`SpoonBotAgentService` can pass it in `WS /v1/ws?api_key=<key>`. Port 8686
is in `EXCLUDED_PREVIEW_PORTS` so the Gateway URL never appears in user
preview links.

## 8. Corrections From Prior Proposals

The previous proposal (`spoonbot-primary-agent-proposal.md`) was a good
starting point but had these issues:

| Issue | In Claude's proposal | Corrected here |
|-------|---------------------|----------------|
| Modifies `transports/base.py` | Yes (extract generic interface) | No -- leave alone, spoon-bot doesn't use transports |
| Modifies `streaming/processor.py` | Yes (accept spoon-bot types) | No -- new adapter produces StreamEvent directly |
| Modifies `tool_handler.py` | Yes (handle spoon-bot format) | No -- adapter produces ToolPayload in correct format |
| Open questions about Gateway API | 4 unresolved | All resolved (verified at commit e8d4868) |
| Missed `StreamContext` typing | Yes | Fixed: `AgentServiceProtocol` (Section 6c) |
| Missed `QueueInjector` coupling | Yes | Handled: `get_active_transport()` returns None, naturally disables it |
| Missed `ContextUsageTracker` | Yes | Handled: skip context_usage_trigger for spoon-bot |
| SDK import count understated | Listed 4 files | Listed all 7 files (Section 2 coupling table) |

## 9. Coupling Points Addressed

Three hidden coupling points identified by Oracle consultation:

| Coupling | Location | Resolution |
|----------|----------|------------|
| `StreamContext.ai_service` typed as `ClaudeAgentService` | `orchestrator.py:47` | `AgentServiceProtocol` (Section 6c) -- both services satisfy it |
| `QueueInjector` calls `transport.write()` | `queue_injector.py:51` | `get_active_transport()` returns `None` -> injector creation skipped |
| `ContextUsageTracker` imports `ClaudeAgentService` | `context_usage.py:129,153` | Pass `None` for `context_usage_trigger` when agent is spoon-bot |

## 10. Key Design Decisions

### New WebSocket per message (not persistent)

Current Claude flow creates a new CLI process per message. We match this
pattern: open WebSocket, send message, collect events, close. Avoids
connection pool management and matches Claudex's stateless stream model.

### Spoon-bot session = Claudex chat_id

Each `chat.send` includes `session_key: str(chat_id)`. This preserves
conversation history isolation within spoon-bot. Spoon-bot manages its own
memory and context per session.

### AgentServiceProtocol (not ABC)

We use a `typing.Protocol` (Section 6c) instead of an ABC. Both
`ClaudeAgentService` and `SpoonBotAgentService` satisfy it structurally
without inheriting anything. This updates the `StreamContext.ai_service`
type annotation so mypy/pyright won't flag type errors, while keeping
zero changes to ClaudeAgentService.

### Thinking blocks are synthetic

Spoon-bot's `agent.thinking` is a status event (`{"status": "processing"}`),
not reasoning content like Claude's ThinkingBlock. We emit a minimal
`{"type": "assistant_thinking", "thinking": "Processing..."}` as a UI
indicator. Frontend renders it as a collapsible block.

## 11. Risks and Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| Spoon-bot Gateway instability | Chat breaks mid-stream | WebSocket reconnection with 3 retries + exponential backoff (see Section 6d) |
| Spoon-bot API changes | Adapter breaks | Pin to commit `e8d4868`, unit tests for adapter with captured payloads |
| Gateway startup delay | First message fails | Readiness loop: poll `GET /ready` with 1s interval, 30s timeout before WebSocket connect |
| Tool ID tracking inaccuracy | Frontend tool hierarchy broken | FIFO queue per tool name (see Section 5/6b) |
| Modal tunnel latency | Slow chat responses | Same latency as existing Claude tunnel proxy -- not a new concern |
| Missing features vs Claude | Users expect parity | Document clearly: no thinking content, no context usage meter, no queue injection, no cost tracking |
| Python 3.12 upgrade breaks tools | anthropic-bridge, pip packages fail | Claude CLI is Node.js (unaffected). Verify anthropic-bridge + pip packages in Phase 1. |
| Sandbox image bloat | ~200MB larger for all users | Accepted for MVP. Revisit with conditional build arg later. |
| Gateway exposed via tunnel | Unauthorized access | Per-sandbox API key + port excluded from preview (Section 7g) |

## 12. What Users Gain vs Lose

### Gained with spoon-bot:

- Multi-LLM provider support (Anthropic, OpenAI, DeepSeek, Gemini, OpenRouter)
- Spoon-bot's tool ecosystem (Web3, custom skills)
- Spoon-bot's memory system (4-layer: short-term, episodic, semantic, procedural)
- Independent upgrade path from Claude

### Lost with spoon-bot (when selected as active agent):

- Extended thinking blocks (actual reasoning content)
- Context usage meter
- Queue injection (send next message before current finishes)
- Cost tracking per message
- Claude-specific agents/skills/commands (`.claude/` directory)

Users can switch between agents in Settings at any time.

## 13. Implementation Phases

### Phase 1: Sandbox Image + Port Plumbing (3-4 days)

- Upgrade sandbox Dockerfile from Python 3.11 to 3.12
- Install spoon-bot (pinned commit `e8d4868`)
- Add port 8686 to `DOCKER_AVAILABLE_PORTS` + `EXCLUDED_PREVIEW_PORTS`
- Update Dockerfile `EXPOSE` line
- Verify existing tools (Claude CLI, anthropic-bridge, pip packages) work
  under Python 3.12
- Test: sandbox boots, `python3 --version` shows 3.12, spoon-bot importable

### Phase 2: Core Integration (4-5 days)

- Create `spoonbot_agent.py` with `get_ai_stream()`
- Create `spoonbot_adapter.py` with event translation (FIFO tool IDs)
- Create `agent_protocol.py` with `AgentServiceProtocol`
- Modify `orchestrator.py` dispatch (15 lines)
- Modify `sandbox.py` for Gateway startup via uvicorn (20 lines)
- DB migration for `user_settings.agent_backend`
- Gateway API key generation + injection
- Unit tests for `SpoonBotAdapter.translate()` with known event shapes
- Test: send message via API, verify StreamEvents in Redis

### Phase 3: Frontend + Settings (2-3 days)

- Agent selector in settings (Claude / Spoon-bot)
- Spoon-bot config fields (provider, API key, model)
- Confirmation dialog works with spoon-bot events
- Test: full end-to-end from UI

### Phase 4: Polish + Edge Cases (2-3 days)

- WebSocket reconnection logic (3 retries + exponential backoff)
- Gateway startup timeout handling
- Idempotent Gateway startup (check if already running)
- Error messages for Gateway failures
- Integration test with mock Gateway

**Total: 12-16 days**

## 14. New Dependencies

| Package | Purpose | Notes |
|---------|---------|-------|
| `aiohttp` | WebSocket client to spoon-bot Gateway | Already in `requirements.txt:16` -- no new dep |
| `spoon-bot` (in sandbox image only) | The agent itself | Not in backend -- only inside sandbox container |

## 15. Comparison with Previous Proposals

| Dimension | Greenfield (Go+Python) | Claude's Modify Claudex | This Proposal |
|-----------|----------------------|------------------------|---------------|
| New code | ~7,000 lines | ~800 lines | ~600 lines |
| Modified code | 0 | ~300 lines (4 files) | ~150 lines (5 files) |
| New processes | Go backend + Python sidecar | 0 | 0 |
| New infra | PostgreSQL, gRPC pipeline | 0 | 0 |
| Dual-agent support | No (spoon-bot only) | Yes (but incomplete) | Yes |
| Effort | 22-32 days | 16-24 days | 12-16 days |
| Risk to existing users | None (separate app) | Medium (modifies shared code) | Low (parallel code, no existing files broken) |
| Open questions | 0 | 4 | 0 |

## 16. Review Tracker

All findings from both reviews are addressed in this revision:

| Finding | Source | Resolution |
|---------|--------|------------|
| Python 3.12 required | OCode B1 | Upgrade sandbox globally (Section 7c) |
| Wrong startup command | OCode B2 | Use uvicorn factory (Section 4, 7b) |
| Port 8080 conflict | OCode B3 | Use 8686, excluded from preview (Section 7d) |
| No get_port_url() API | OCode B4 | MVP Modal only, use `tunnels[8686].url` directly |
| Per-chat vs per-user | OCode B5 | Per-user global default (Section 7e) |
| SDK import count understated | Claude B1 | Listed all 7 files (Section 2) |
| WebSocket lifecycle gaps | Claude B2 | Defined all 5 scenarios (Section 6d) |
| No test plan | Claude C1 | Unit tests in Phase 2, integration test in Phase 4 |
| Estimate too low | Both C5 | Revised to 12-16 days |
| Duck-typing without Protocol | Claude C3 | `AgentServiceProtocol` (Section 6c) |
| Sandbox image bloat | Claude C4 | Accepted for MVP, documented (Section 7c) |
| Tool ID correlation breaks | OCode C3 | FIFO queue per tool name (Section 5, 6b) |
| Gateway security | OCode C4 | Per-sandbox API key + excluded port (Section 7g) |
| Gateway lifecycle | OCode C2 | `background=True`, idempotent startup (Section 7b) |
| open_questions: 0 was false | OCode C1 | All decisions now resolved (frontmatter) |
