---
title: "Agent Sandbox Approach Comparison: Spoon-bot Integration"
status: investigation-complete
created: 2026-02-07
---

## Executive Summary

Three approaches investigated for building an agent sandbox with
[spoon-bot](https://github.com/XSpoonAi/spoon-bot) as the primary agent.
**Approach 2 (Modal greenfield) is recommended** for MVP based on lowest
effort, fastest time-to-demo, and acceptable trade-offs.

## Spoon-bot Investigation Findings

### Architecture
- **3 modes**: Agent (autonomous), Interactive (CLI), Gateway (WebSocket+REST)
- **Gateway API**: FastAPI + uvicorn on `0.0.0.0:8080`, WebSocket at `/v1/ws`
- **Protocol**: JSON-based, bidirectional:
  - Client->Server: `{"type":"request", "id":"...", "method":"chat.send", "params":{"message":"..."}}`
  - Server->Client events: `agent.thinking`, `agent.streaming`, `agent.tool_call`,
    `agent.tool_result`, `agent.complete`, `agent.error`
  - Streaming via `WSStreamChunk`: `{"type":"stream", "chunk":"...", "done":false}`
  - Confirmation flow: `confirm.request` / `confirm.respond`
- **Session management**: switch, list, clear, export, import via WebSocket methods

### Tool System
- Native OS tools: `shell` (60s timeout), `read_file`, `write_file`, `edit_file`, `list_dir`
- MCP support: stdio, npx, uvx, SSE, HTTP/WebSocket transports
- Skills: markdown scripts in `workspace/skills/`
- Extension: spoon-toolkit (40+ blockchain/Web3 tools)

### Memory
- Four-layer: file-based (`~/.spoon-bot/workspace/memory/`), short-term,
  Mem0 (optional external), checkpointer
- File-based memory persists across restarts if workspace dir is preserved
- Mem0 requires external service (optional)

### Container Support
- **Dockerfile and docker-compose.yml present** in repo
- Python 3.12+ required
- Key deps: spoon-ai-sdk, langgraph, FastAPI, uvicorn
- Gateway extra: `pip install -e ".[gateway]"`

### Maturity Assessment
- **Very early stage**: 19 commits, 1 star, 0 forks, created ~Feb 2026
- MIT license, single-developer project
- Gateway module is well-structured but **untested in production**
- **HIGH RISK**: API may change significantly, limited community support

## Approach 1: Modify Claudex

### Coupling Analysis (from source code review)

| Coupling Point | File | Lines | Difficulty |
|---------------|------|-------|------------|
| CLI command building | `transports/base.py:162-262` | ~100 LOC | **Hard** - 40+ Claude CLI flags, deeply integrated |
| Stream JSON parsing | `transports/base.py:287-363` | ~80 LOC | **Medium** - generic NDJSON parser, but expects Claude format |
| SDK types | `streaming/processor.py:7-16` | 7 imports | **Hard** - TextBlock, ToolUseBlock, ThinkingBlock etc. |
| Tool handling | `tool_handler.py:6` | Throughout | **Medium** - uses ToolUseBlock but logic is generic |
| Permission modes | `claude_agent.py:35,53-57` | ~10 LOC | **Easy** - simple string mapping |
| System prompt preset | `claude_agent.py:511-514` | ~5 LOC | **Easy** - `"preset": "claude_code"` |
| ClaudeSDKClient usage | `claude_agent.py:234-244` | ~20 LOC | **Hard** - core execution loop |

### Reusable Components (no changes needed)
- API routes (`backend/app/api/`) - generic REST endpoints
- DB models (`backend/app/models/`) - Chat, User, Message
- Frontend chat UI - renders stream events (format-agnostic)
- Sandbox providers (`modal_provider.py`) - container lifecycle
- File tree rendering pipeline
- Terminal/PTY support
- VS Code integration, VNC, port forwarding

### Effort Estimate

| Phase | Work | Person-days |
|-------|------|-------------|
| Phase 1: SpoonBot Gateway Transport | New `SpoonBotTransport` class, WebSocket client | 5-7 |
| Phase 2: Stream Event Translation | Map spoon-bot events to claudex `StreamEvent` format | 3-5 |
| Phase 3: Sandbox + Lifecycle | Modify Docker image, install Python 3.12 + spoon-bot, start Gateway on init | 3-4 |
| Phase 4: Config + UI | Agent selection UI, spoon-bot settings, LLM provider config | 2-3 |
| Testing + edge cases | Integration tests, error handling, reconnection | 3-5 |
| **Total** | | **16-24 days** |

### Key Risks
- `claude_agent_sdk` is deeply embedded - 3 import sites, used for types throughout
- Spoon-bot Gateway API stability unknown (19 commits, early stage)
- Two execution models: Claude uses CLI+NDJSON, spoon-bot uses WebSocket
- Must maintain Claude support while adding spoon-bot (increased complexity)
- Docker image size increase (Python 3.12 + spoon-bot deps alongside Node.js + Claude CLI)

## Approach 2: Modal Greenfield

### Modal SDK Verification (confirmed from docs)

| API | Status | Notes |
|-----|--------|-------|
| `Sandbox.create()` | Confirmed | app, image, cpu, memory, volumes, encrypted_ports, timeout, idle_timeout |
| `snapshot_filesystem()` | Confirmed | Returns `Image`, default 55s timeout |
| `Image.from_id()` | Confirmed | Restore sandbox from snapshot |
| `sandbox.exec()` | Confirmed | With pty, env, timeout, workdir support |
| `sandbox.open()` | Confirmed (Alpha) | File read/write |
| `sandbox.tunnels()` | Confirmed | Port forwarding |
| `sandbox.ls()` | Confirmed (Alpha) | Directory listing |
| `Volume.from_name()` | Confirmed | create_if_missing=True |
| `Volume.read_file()` | Confirmed | AsyncGenerator[bytes] for offline reads |
| `Volume.listdir()` | Confirmed | recursive=True/False |
| `Volume.commit()` | Confirmed | Flush writes to durable storage |

### Architecture

```
Browser  --->  FastAPI Backend  --->  Modal Sandbox
  |               |                    (spoon-bot Gateway mode)
  |               |                    Python 3.12 container
  |               |<-- WebSocket ----> ws://sandbox:8080/v1/ws
  |               |
  |<-- SSE/WS --- Event translation layer
  |
  v
React Frontend (chat + terminal + file browser)
```

### What to Borrow from Claudex
- **File tree rendering flow**: `find` + parse -> nested structure (concept, not code)
- **Terminal/PTY pattern**: `sandbox.exec(pty=True)` + tmux
- **Port forwarding**: `sandbox.tunnels()` already used in claudex
- **Stream event format**: Frontend event types (assistant_text, tool_started, etc.)

### Effort Estimate

| Component | Work | Person-days |
|-----------|------|-------------|
| Backend API (FastAPI) | Auth, chat CRUD, sandbox lifecycle, file ops, WebSocket proxy | 5-7 |
| Frontend (React) | Chat UI, terminal, file browser, settings | 8-12 |
| Modal integration | Sandbox create/stop/resume, snapshot, Volume lifecycle | 3-4 |
| Spoon-bot integration | Container image, Gateway startup, event translation | 3-5 |
| File access (running+stopped) | sandbox.open/ls + Volume.read_file/listdir | 2-3 |
| Terminal/PTY | sandbox.exec(pty=True) + WebSocket relay | 2-3 |
| Auth + user management | JWT, user DB, settings storage | 2-3 |
| DB + migrations | PostgreSQL, Alembic, Chat/User/Message models | 2-3 |
| **Total** | | **27-40 days** |

### Modal Limitations
- **24h max sandbox lifetime** - must snapshot+restore transparently
- **Snapshot timeout**: 55s default, may fail for large diffs
- **No GPU + snapshot combo** (not needed for coding agent)
- **Vendor lock-in**: Modal-only, no on-prem
- **Pricing**: ~$0.60/hr for 2CPU+4GB, ~$0.35/GB/mo storage

## Approach 3: EKS + S3 Greenfield

### Architecture
```
Browser --> Backend API --> K8s Pod
                            |- workspace container (Python 3.12 + spoon-bot)
                            |- sidecar (HTTP file server + S3 sync)
                            |- init container (S3 download)
                            +- PVC (/workspace)
```

### Effort Estimate

| Component | Work | Person-days |
|-----------|------|-------------|
| EKS cluster setup | VPC, subnets, node groups, IAM roles, ingress controller | 5-7 |
| Pod lifecycle manager | Go/client-go: create, stop, start, destroy, status | 7-10 |
| Rootfs snapshot system | find+tar scripts, marker file, exclude lists | 3-5 |
| S3 sync sidecar | Go or Python: upload workspace, download on start | 5-7 |
| HTTP file server sidecar | Serve files via HTTP when pod is running | 3-4 |
| Backend API | FastAPI: chat, sandbox proxy, file ops, auth | 5-7 |
| Frontend (React) | Chat UI, terminal, file browser, settings | 8-12 |
| Spoon-bot container image | Dockerfile, Gateway mode setup, healthcheck | 2-3 |
| WebSocket proxy | Backend <-> pod spoon-bot Gateway relay | 3-4 |
| CI/CD pipeline | Image build, push to ECR, deploy manifests | 3-5 |
| Monitoring + alerting | Prometheus, Grafana, alerting rules | 3-5 |
| **Total** | | **47-69 days** |

### Operational Overhead
- EKS cluster upgrades: quarterly, 1-2 days each
- Node autoscaling: ongoing tuning
- Networking: VPC, security groups, ALB maintenance
- Storage lifecycle: S3 policies, PVC garbage collection
- **Estimated ongoing ops: 0.5-1.0 FTE**

### Cost Analysis (monthly)

| Users | EKS Control | Compute | Storage (EBS+S3) | Total |
|-------|-------------|---------|-------------------|-------|
| 10 | $73 | $20-40 | $10 | $103-123 |
| 50 | $73 | $100-200 | $30 | $203-303 |
| 100 | $73 | $200-400 | $52 | $325-525 |

### Key Risks
- `find -newer` rootfs diff is fragile (race conditions, symlinks, special files)
- Pod eviction = data loss (no periodic S3 backup in MVP)
- K8s networking complexity for WebSocket proxying to per-user pods
- Longest time to first working demo
- Highest ongoing operational burden

## Comparison Matrix

### Feasibility (1-5, 5=best)

| Dimension | Approach 1 (Modify Claudex) | Approach 2 (Modal) | Approach 3 (EKS+S3) |
|-----------|---------------------------|--------------------|--------------------|
| Technical feasibility | 4 | 5 | 3 |
| Spoon-bot integration | 3 | 4 | 4 |
| Rootfs persistence | 3 (inherits claudex checkpoint) | 5 (snapshot_filesystem) | 3 (find+tar) |
| File access when stopped | 3 (needs new work) | 5 (Volume API) | 4 (S3 direct) |
| Terminal/PTY | 5 (already works) | 4 (Modal exec pty) | 3 (needs proxy) |
| Developer experience | 4 (full claudex UI) | 3 (must build UI) | 2 (must build everything) |
| **Average** | **3.7** | **4.3** | **3.2** |

### Effort Comparison

| | Approach 1 | Approach 2 | Approach 3 |
|--|-----------|-----------|-----------|
| Build effort | 16-24 days | 27-40 days | 47-69 days |
| Ongoing ops | Low (claudex infra) | Very low (~4 hrs/mo) | High (0.5-1.0 FTE) |
| Time to first demo | ~2 weeks | ~3 weeks | ~6 weeks |
| Codebase to maintain | Claudex fork + adapter | New, smaller | New, largest |

### Maintainability

| Factor | Approach 1 | Approach 2 | Approach 3 |
|--------|-----------|-----------|-----------|
| Upstream dependency | Claudex (active, may diverge) | Modal SDK (stable) | K8s + AWS (stable but complex) |
| Vendor lock-in | Claudex architecture | Modal (medium) | AWS (medium), portable to any K8s |
| Team skills needed | Python, TypeScript, claudex internals | Python, TypeScript, Modal | Go, Python, TypeScript, K8s, AWS |
| Complexity | Medium (adapter layer) | Low-Medium | High |
| On-prem possible | No (Modal-dependent via claudex) | No (Modal cloud only) | Yes |

### Cost at 50 Users (monthly)

| | Approach 1 | Approach 2 | Approach 3 |
|--|-----------|-----------|-----------|
| Infrastructure | ~$150 (Modal via claudex) | ~$150 (Modal direct) | ~$250 (EKS+EC2+S3) |
| Ops labor | ~$0 | ~$0 | ~$2,000-4,000 (part-time FTE) |
| **Total** | **~$150** | **~$150** | **~$2,250-4,150** |

## Recommendation

### For MVP: Approach 2 (Modal Greenfield) -- with a caveat

**Primary recommendation**: Build from scratch with Modal.

**Rationale**:
1. **Best persistence story**: `snapshot_filesystem()` is strictly superior to
   both claudex's rsync checkpoints and K8s find+tar for rootfs preservation
2. **Zero ops burden**: No cluster management, no S3 lifecycle, no node scaling
3. **Acceptable effort**: ~30 days is higher than Approach 1 (~20 days) but
   produces a cleaner, purpose-built system without claudex coupling baggage
4. **Lower risk**: No dependency on claudex upstream or claude_agent_sdk internals
5. **Volume API for offline access**: `read_file()` and `listdir()` work when
   sandbox is stopped -- solves the file access gap cleanly

**Why not Approach 1 (Modify Claudex)**:
- Claudex is tightly coupled to `claude_agent_sdk` (7 coupling points, 3 "Hard")
- Maintaining a claudex fork creates long-term merge burden
- The 16-24 day estimate assumes no surprises, but deep SDK coupling suggests
  hidden complexity
- You'd be fighting claudex's architecture rather than building for your use case

**Why not Approach 3 (EKS+S3)**:
- 2-3x the effort of other approaches
- Highest ongoing operational cost
- Rootfs persistence (find+tar) is the weakest of all three approaches
- Only justified if on-prem or >500 users is a near-term requirement

### Critical Risk: Spoon-bot Maturity

**All three approaches share this risk.** Spoon-bot has 19 commits, 1 star,
and is days old. The Gateway API looks well-structured but is untested.

**Mitigation**: Start with a thin integration layer. Build the sandbox
infrastructure (Modal lifecycle, file access, terminal) independently of
spoon-bot specifics. Use a simple WebSocket proxy pattern so the agent can
be swapped later if spoon-bot proves unstable.

### Suggested MVP Scope (Approach 2)

1. Modal sandbox with spoon-bot in Gateway mode
2. WebSocket proxy: browser <-> backend <-> spoon-bot in sandbox
3. Chat UI (minimal React): send message, see streaming response
4. File browser: list files, read content (running + stopped via Volume)
5. Terminal: PTY via Modal exec
6. Stop/Resume: snapshot_filesystem + Image.from_id
7. Single user, no auth for MVP
