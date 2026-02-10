---
title: "Spoon-bot Integration Implementation Review"
created: 2026-02-08
proposal: spoonbot-claudex-integration-proposal.md
implementations:
  codex:
    branch: shenjun/intergrate-spoon-bot
    commit: "2251591"
    stats: "27 files, +1197/-58"
  ocode:
    branch: shenjun/intergrate-spoon-bot-ocode
    commit: "42d1890"
    stats: "22 files, +793/-26"
winner: codex
---

## Summary

Both implementations cover all 10 proposal components. Codex branch is more
mature (has tests, cleaner module separation, better frontend gating).

## Component Completeness

| Component | Codex | OCode |
|-----------|-------|-------|
| `spoonbot_agent.py` | Present (499 lines, A) | Present (A) |
| `agent_protocol.py` | Present (40 lines, A) | Present (31 lines, A) |
| `spoonbot_adapter.py` | Present (120 lines, A) | Present (A) |
| `spoonbot_gateway.py` (bonus) | Present (28 lines) | N/A (inline in constants) |
| `orchestrator.py` dispatch | Present (A) | Present (A) |
| `sandbox.py` Gateway startup | Present (A) | Present (A) |
| `Dockerfile` Python 3.12 + spoon-bot | Present (A) | Present (A) |
| `constants.py` port 8686 | Present (A) | Present (A) |
| DB migration | Present (A) | Present (B+) -- hand-crafted revision ID |
| Frontend agent selector | Present (A) | Present (A) |
| Gateway security | Present (A-) | Present (A) |
| `chat.py` / `scheduler.py` plumbing | Present (A) | Present (A) |
| Tests | **Partial** (adapter + settings) | **Missing** |

## Key Differences

### Codex advantages

- Has unit tests (`test_spoonbot_adapter.py`, `test_settings.py`)
- Separated gateway key derivation into own module (`spoonbot_gateway.py`)
- Uses `collections.deque` for FIFO queues (O(1) vs O(n) list.pop(0))
- More defensive adapter code (`_normalize_tool_input`, `_normalize_result`)
- Frontend disables spoon-bot radio when sandbox_provider != modal
- Idempotent gateway startup (checks `_is_spoonbot_ready()` first)

### OCode advantages

- Leaner (~400 fewer lines)
- Uses `getattr()` defensive access for settings fields (safer during migration)
- `derive_gateway_api_key` uses HMAC-SHA256 (more cryptographically principled)
- Simpler adapter without helper methods

### Shared bugs

- `confirm.request` `description` -> `tool_input` type mismatch (string vs JSONDict)
- Migration revision ID may need regeneration via Alembic
- No idempotency check for Gateway startup in OCode (Codex has it)

### Codex-only issues

- Module-level `import modal` (tighter coupling)
- Redundant gateway readiness check (sandbox.py + agent service)

### OCode-only issues

- `agent_backend` in `TAB_FIELDS` triggers false "unsaved changes" banner
- No tests at all
- Queue continuation re-reads `agent_backend` from DB (mid-conversation switch)
- Gateway backgrounded via shell `&` instead of `background=True` param

## Key Behaviors Checklist (both pass)

| Behavior | Codex | OCode |
|----------|-------|-------|
| WebSocket reconnection (3 retries + backoff) | Yes | Yes |
| Gateway readiness polling (30s timeout) | Yes | Yes |
| Tool ID FIFO queue per tool name | Yes | Yes |
| Session key = str(chat_id) | Yes | Yes |
| Permission/confirmation flow | Yes | Yes |
| Cancel via chat.cancel | Yes | Yes |
| StreamContext.ai_service typed as Protocol | Yes | Yes |
| context_usage_trigger skipped for spoonbot | Yes | Yes |
| QueueInjector disabled for spoonbot | Yes | Yes |

## Blockers for Manual Testing

1. **Migration ID**: Must regenerate via `alembic revision --autogenerate`
2. **Sandbox Docker image**: Must rebuild with Python 3.12 + spoon-bot

## Manual Testing Steps (after fixing blockers)

1. Rebuild sandbox image:
   ```
   cd sandbox/docker && docker build -t claudex-sandbox .
   ```
   Verify: python3 --version shows 3.12, `import spoon_bot` succeeds

2. Regenerate + run migration:
   ```
   cd backend && alembic revision --autogenerate -m "add_spoonbot_settings"
   alembic upgrade head
   ```

3. Start Claudex (docker-compose or local dev)

4. Configure agent in Settings > General:
   - Select "Spoon-bot" radio
   - Set LLM Provider (e.g., "anthropic")
   - Enter API key
   - Set model name (e.g., "claude-sonnet-4-5-20250929")
   - Save

5. Create new chat (must use Modal sandbox provider)

6. Send test message like "Hello, what can you do?"

7. Verify:
   - Sandbox boots with Gateway on port 8686
   - Stream events appear in chat
   - Tool calls render correctly
   - Permission dialog for risky tool calls
   - Cancel button stops stream

8. Edge cases:
   - Switch back to Claude (new chat should use Claude)
   - Kill Gateway inside sandbox, verify reconnection + error
   - Test with different LLM providers
