---
title: "Implementation Proposal: Modal + Spoon-bot Agent Sandbox"
status: draft
created: 2026-02-07
updated: 2026-02-07
based_on: claude-notes/sandbox-approach-comparison.md
language_decision: Go primary, Python sidecar for Modal SDK
---

## 1. Goal

Build an agent sandbox platform where users get isolated containers running
spoon-bot as the primary AI agent. Full filesystem persistence (including
`apt install` changes) must survive stop/start cycles. Files must be
accessible when sandbox is stopped.

## 2. Language Strategy

**Go for the main backend.** Python sidecar for Modal SDK operations only.

The Modal SDK (`modal` Python package) is the only Python-only dependency.
All other components -- HTTP API, WebSocket proxy, terminal relay, auth,
database -- are better served by Go.

```
Go Backend (main process)          Python Sidecar (Modal ops only)
  - HTTP API (gin/echo/chi)          - gRPC server (grpcio)
  - WebSocket proxy                  - modal.Sandbox.create/stop/resume
  - Terminal relay                   - modal.Volume read/list
  - Auth (JWT)                       - snapshot_filesystem()
  - DB (sqlc/pgx)                    - Thin wrapper, ~200 lines
  - Chat/file logic
        |
        +--- gRPC --------------------+
```

**Why this split:**
- Modal SDK has no Go equivalent and no stable public REST API
- Go handles high-concurrency WebSocket proxying better than asyncio
- Go binary deploys as single static binary (simpler ops)
- Python sidecar is stateless, restartable, and tiny

## 3. Architecture Overview

```
+-------------------+     +-------------+     +-----------+     +------------------+
|   React Frontend  |     |  Go Backend |     | Python    |     | Modal Sandbox    |
|                   |     |             |     | Sidecar   |     |                  |
|  Chat UI     ----WS---> WS Proxy  ----WS--(tunnel)----WS---> spoon-bot :8080   |
|  Terminal    ----WS---> Term Relay ---gRPC-> exec(pty) -----> sandbox.exec(pty) |
|  File Browser --HTTP--> File API  ---gRPC-> file ops  -----> sandbox.open/Vol  |
|  Settings    --HTTP--> Config API    |     |           |     |                  |
+-------------------+     +-------------+     +-----------+     +------------------+
                                |                                      |
                           PostgreSQL                            Modal Volume
                           (users, chats,                        (offline file
                            sandbox state)                        access)
```

### Component Responsibilities

| Component | Language | Purpose |
|-----------|----------|---------|
| Go Backend | Go | HTTP/WS server, auth, chat CRUD, DB, WebSocket proxy |
| Python Sidecar | Python | Modal SDK wrapper: sandbox lifecycle, volume ops |
| React Frontend | TypeScript | Chat, terminal, file browser, settings UI |
| Modal Sandbox | Python (inside) | Isolated container running spoon-bot Gateway |
| Modal Volume | - | Persistent storage for offline file access |
| PostgreSQL | - | Users, chats, sandbox state, snapshots |

## 4. Data Flow

### 3.1 Create Sandbox

```
User clicks "New Chat"
  -> POST /api/v1/chats
  -> Backend:
     1. Create Chat record (status=creating)
     2. modal.Volume.from_name(f"sb-{chat_id}", create_if_missing=True)
     3. modal.Sandbox.create(
          app=app,
          image=spoonbot_image,       # Python 3.12 + spoon-bot[gateway]
          cpu=2, memory=4096,
          volumes={"/persist": vol},
          encrypted_ports=[8080],      # spoon-bot Gateway
          timeout=86400,               # 24h max
          idle_timeout=3600,           # 1h idle auto-stop
        )
     4. sandbox.exec("spoon-bot", "--mode", "gateway", "--host", "0.0.0.0", "--port", "8080")
     5. Wait for Gateway healthcheck: GET sandbox.tunnels()[8080]/health
     6. Store sandbox_id, volume_name in Chat
     7. Update Chat status=running
  -> Return chat with sandbox info
```

### 3.2 Send Message (Chat)

```
User types message in Chat UI
  -> WebSocket: /ws/chat/{chat_id}
  -> Go Backend:
     1. Look up tunnel_url from cache (or call sidecar.GetTunnelURL(sandbox_id))
     2. Dial wss://{tunnel_url}/v1/ws (gorilla/websocket)
     3. Forward: {"type":"request", "method":"chat.send", "params":{"message":"..."}}
  -> Relay events back to browser (Go goroutines, bidirectional):
     agent.thinking  -> {"type":"assistant_thinking", "thinking":"..."}
     agent.streaming -> {"type":"assistant_text", "text":"..."}
     agent.tool_call -> {"type":"tool_started", "tool":{...}}
     agent.tool_result -> {"type":"tool_completed", "tool":{...}}
     agent.complete  -> {"type":"result", "content":"..."}
```

### 3.3 Stop Sandbox

```
User clicks "Stop" or idle_timeout triggers
  -> POST /api/v1/chats/{id}/stop
  -> Go Backend calls Python sidecar via gRPC:
     sidecar.StopSandbox(sandbox_id, volume_name)
       -> Python: sandbox.exec("rsync -a --delete /home/user/ /persist/")
       -> Python: vol.commit()
       -> Python: image = sandbox.snapshot_filesystem()
       -> Python: sandbox.terminate()
       -> Returns: snapshot_image_id
  -> Go Backend: Store snapshot_image_id, update Chat status=stopped
```

### 3.4 Resume Sandbox

```
User opens a stopped chat
  -> POST /api/v1/chats/{id}/resume
  -> Go Backend calls Python sidecar via gRPC:
     sidecar.ResumeSandbox(snapshot_image_id, volume_name, env_vars)
       -> Python: image = modal.Image.from_id(snapshot_image_id)
       -> Python: vol = modal.Volume.from_name(volume_name)
       -> Python: sandbox = modal.Sandbox.create(image=image, volumes={...})
       -> Python: start spoon-bot Gateway, wait for health
       -> Returns: new sandbox_id, tunnel_url
  -> Go Backend: Update sandbox_id, tunnel_url, status=running
```

### 3.5 File Access (Stopped)

```
User browses files in stopped sandbox
  -> GET /api/v1/chats/{id}/files
  -> Go Backend checks chat.status == "stopped"
  -> Go calls sidecar.ListFilesOffline(volume_name, "/")
       -> Python: vol.listdir("/", recursive=True)
       -> Returns: list of FileEntry
  -> Return file tree

  -> GET /api/v1/chats/{id}/files/content?path=project/main.py
  -> Go calls sidecar.ReadFileOffline(volume_name, "project/main.py")
       -> Python: b"".join(vol.read_file("project/main.py"))
       -> Returns: file bytes
  -> Return content
```

## 5. Implementation Phases

### Phase 1: Foundation (6-8 days)

**Goal**: Go backend + Python sidecar + Modal sandbox lifecycle. Test via curl.

#### 1a. Project scaffold

```
spoon-sandbox/
  go-backend/
    cmd/server/main.go         # Entry point
    internal/
      config/config.go         # Env-based config
      db/
        db.go                  # pgx connection pool
        queries.sql.go         # sqlc generated
        migrations/             # golang-migrate
      handler/
        auth.go                # JWT register/login
        chat.go                # Chat CRUD
        sandbox.go             # Stop/resume/destroy
        files.go               # File tree + content
        ws_chat.go             # WebSocket proxy to spoon-bot
        ws_terminal.go         # Terminal PTY relay
      middleware/
        auth.go                # JWT middleware
      model/
        chat.go                # Chat struct
        user.go                # User struct
      service/
        sandbox_client.go      # gRPC client to Python sidecar
        event_translator.go    # spoon-bot -> frontend event mapping
    proto/
      sandbox.proto            # gRPC service definition
    go.mod
    go.sum
    Dockerfile
  py-sidecar/
    server.py                  # gRPC server (~200 lines)
    sandbox_ops.py             # Modal SDK operations
    proto/
      sandbox_pb2.py           # generated
      sandbox_pb2_grpc.py      # generated
    requirements.txt           # modal, grpcio, protobuf
    Dockerfile
  frontend/                    # Phase 3
  docker-compose.yml           # PostgreSQL + go-backend + py-sidecar
  proto/
    sandbox.proto              # Shared proto definition
```

#### 1b. gRPC service definition (shared proto)

```protobuf
syntax = "proto3";
package sandbox;

service SandboxService {
  rpc CreateSandbox(CreateRequest) returns (CreateResponse);
  rpc StopSandbox(StopRequest) returns (StopResponse);
  rpc ResumeSandbox(ResumeRequest) returns (ResumeResponse);
  rpc DestroySandbox(DestroyRequest) returns (DestroyResponse);
  rpc GetTunnelURL(TunnelRequest) returns (TunnelResponse);
  rpc ExecCommand(ExecRequest) returns (ExecResponse);
  rpc ListFilesOffline(ListFilesRequest) returns (ListFilesResponse);
  rpc ReadFileOffline(ReadFileRequest) returns (ReadFileResponse);
}

message CreateRequest {
  string chat_id = 1;
  int32 cpu = 2;
  int32 memory_mb = 3;
  map<string, string> env_vars = 4;  // LLM API keys etc
}
message CreateResponse {
  string sandbox_id = 1;
  string volume_name = 2;
  string tunnel_url = 3;
}

message StopRequest {
  string sandbox_id = 1;
  string volume_name = 2;
}
message StopResponse {
  string snapshot_image_id = 1;
}

message ResumeRequest {
  string snapshot_image_id = 1;
  string volume_name = 2;
  map<string, string> env_vars = 3;
}
message ResumeResponse {
  string sandbox_id = 1;
  string tunnel_url = 2;
}

message DestroyRequest {
  string sandbox_id = 1;  // empty if already stopped
  string volume_name = 2;
}
message DestroyResponse {}

message TunnelRequest {
  string sandbox_id = 1;
}
message TunnelResponse {
  string tunnel_url = 1;
}

message ExecRequest {
  string sandbox_id = 1;
  string command = 2;
  int32 timeout_seconds = 3;
}
message ExecResponse {
  string stdout = 1;
  string stderr = 2;
  int32 exit_code = 3;
}

message ListFilesRequest {
  string volume_name = 1;
  string path = 2;
  bool recursive = 3;
}
message FileEntry {
  string path = 1;
  string type = 2;   // "file" or "dir"
  int64 size = 3;
}
message ListFilesResponse {
  repeated FileEntry entries = 1;
}

message ReadFileRequest {
  string volume_name = 1;
  string path = 2;
}
message ReadFileResponse {
  bytes content = 1;
  bool is_binary = 2;
}
```

#### 1c. Python sidecar (~200 lines)

```python
# py-sidecar/server.py
import grpc, modal, asyncio
from concurrent import futures
import sandbox_pb2, sandbox_pb2_grpc

APP_NAME = "spoon-sandbox"

class SandboxServicer(sandbox_pb2_grpc.SandboxServiceServicer):
    def __init__(self):
        self._app = None

    async def _get_app(self):
        if not self._app:
            self._app = await modal.App.lookup.aio(APP_NAME, create_if_missing=True)
        return self._app

    async def CreateSandbox(self, request, context):
        app = await self._get_app()
        vol_name = f"sb-{request.chat_id[:12]}"
        vol = modal.Volume.from_name(vol_name, create_if_missing=True)
        image = modal.Image.from_registry("ghcr.io/xspoonai/spoon-bot:latest")

        sb = await modal.Sandbox.create.aio(
            app=app, image=image, cpu=request.cpu or 2,
            memory=request.memory_mb or 4096,
            volumes={"/persist": vol}, encrypted_ports=[8080],
            timeout=86400, idle_timeout=3600,
            env=dict(request.env_vars),
        )
        # Start spoon-bot Gateway
        await sb.exec.aio("bash", "-c",
            "spoon-bot --mode gateway --host 0.0.0.0 --port 8080 &")
        tunnels = sb.tunnels(timeout=60)
        tunnel_url = tunnels[8080].url

        return sandbox_pb2.CreateResponse(
            sandbox_id=str(sb.object_id),
            volume_name=vol_name,
            tunnel_url=tunnel_url,
        )

    async def StopSandbox(self, request, context):
        sb = await modal.Sandbox.from_id.aio(request.sandbox_id)
        proc = await sb.exec.aio("bash", "-c",
            "rsync -a --delete /home/user/ /persist/")
        await proc.wait.aio()
        vol = modal.Volume.from_name(request.volume_name)
        vol.commit()
        image = sb.snapshot_filesystem()
        await sb.terminate.aio()
        return sandbox_pb2.StopResponse(snapshot_image_id=image.object_id)

    async def ResumeSandbox(self, request, context):
        app = await self._get_app()
        image = modal.Image.from_id(request.snapshot_image_id)
        vol = modal.Volume.from_name(request.volume_name)
        sb = await modal.Sandbox.create.aio(
            app=app, image=image, cpu=2, memory=4096,
            volumes={"/persist": vol}, encrypted_ports=[8080],
            timeout=86400, idle_timeout=3600,
            env=dict(request.env_vars),
        )
        await sb.exec.aio("bash", "-c",
            "spoon-bot --mode gateway --host 0.0.0.0 --port 8080 &")
        tunnels = sb.tunnels(timeout=60)
        return sandbox_pb2.ResumeResponse(
            sandbox_id=str(sb.object_id), tunnel_url=tunnels[8080].url)

    # ... DestroyRequest, ListFilesOffline, ReadFileOffline similarly thin
```

#### 1d. Go database schema (sqlc + golang-migrate)

```sql
-- migrations/001_init.up.sql
CREATE TABLE users (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    email VARCHAR(255) UNIQUE NOT NULL,
    hashed_password VARCHAR(255) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE chats (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id UUID NOT NULL REFERENCES users(id),
    title VARCHAR(255) NOT NULL DEFAULT 'New Chat',
    sandbox_id VARCHAR(128),
    sandbox_status VARCHAR(16) NOT NULL DEFAULT 'creating',
    snapshot_image_id VARCHAR(128),
    volume_name VARCHAR(128),
    tunnel_url TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE messages (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    chat_id UUID NOT NULL REFERENCES chats(id) ON DELETE CASCADE,
    role VARCHAR(16) NOT NULL,
    content TEXT NOT NULL,
    metadata_json JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_chats_user_id ON chats(user_id);
CREATE INDEX idx_messages_chat_id ON messages(chat_id);
```

#### 1e. REST API endpoints (Go)

```
POST   /api/v1/auth/register     # Create user
POST   /api/v1/auth/login        # JWT token
POST   /api/v1/chats             # Create chat -> gRPC CreateSandbox
GET    /api/v1/chats             # List user's chats
GET    /api/v1/chats/{id}        # Get chat details
DELETE /api/v1/chats/{id}        # Destroy -> gRPC DestroySandbox
POST   /api/v1/chats/{id}/stop   # gRPC StopSandbox
POST   /api/v1/chats/{id}/resume # gRPC ResumeSandbox
GET    /api/v1/chats/{id}/files  # Running: gRPC ExecCommand("find...")
                                 # Stopped: gRPC ListFilesOffline
GET    /api/v1/chats/{id}/files/content  # Running: gRPC ExecCommand("cat...")
                                         # Stopped: gRPC ReadFileOffline
WS     /ws/chat/{id}             # WebSocket proxy (Go, gorilla/websocket)
WS     /ws/terminal/{id}         # Terminal relay (Go, gorilla/websocket)
```

Go HTTP framework: `chi` or `echo` (lightweight, standard-library compatible).
DB: `pgx` + `sqlc` (type-safe queries, no ORM overhead).

**Deliverable**: Go backend + Python sidecar that can create/stop/resume
sandboxes, verified via curl. gRPC communication working between the two.

### Phase 2: Agent WebSocket Proxy (3-5 days)

**Goal**: Relay messages between browser and spoon-bot Gateway in sandbox.

#### 2a. Event translation layer

Map spoon-bot WebSocket events to a frontend-friendly format:

| Spoon-bot Event | Frontend Event | Data Mapping |
|----------------|---------------|-------------|
| `agent.thinking` | `{"type":"thinking", "status":"processing"}` | Pass through |
| `agent.streaming` | `{"type":"assistant_text", "text":"..."}` | `data.chunk` -> `text` |
| `agent.tool_call` | `{"type":"tool_started", "tool":{...}}` | `data.tool_name`, `data.arguments` |
| `agent.tool_result` | `{"type":"tool_completed", "tool":{...}}` | `data.result`, `data.is_error` |
| `agent.complete` | `{"type":"result", "content":"..."}` | `data.response` -> `content` |
| `agent.error` | `{"type":"error", "message":"..."}` | `data.message` |
| `confirm.request` | `{"type":"confirmation", ...}` | `data.action`, `data.description` |

#### 2b. WebSocket proxy implementation (Go)

```go
// handler/ws_chat.go
func (h *ChatWSHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
    chatID := chi.URLParam(r, "chatID")
    chat, err := h.db.GetChat(r.Context(), chatID)
    // ... auth check, error handling

    // Upgrade browser connection
    browserConn, _ := h.upgrader.Upgrade(w, r, nil)
    defer browserConn.Close()

    // Connect to spoon-bot Gateway inside sandbox
    tunnelURL := strings.Replace(chat.TunnelURL, "https://", "wss://", 1)
    agentURL := tunnelURL + "/v1/ws"
    agentConn, _, _ := websocket.DefaultDialer.Dial(agentURL, nil)
    defer agentConn.Close()

    ctx, cancel := context.WithCancel(r.Context())
    defer cancel()

    // Browser -> Agent goroutine
    go func() {
        defer cancel()
        for {
            _, msg, err := browserConn.ReadMessage()
            if err != nil { return }
            var req BrowserMessage
            json.Unmarshal(msg, &req)
            spoonMsg := translateToSpoonBot(req)
            agentConn.WriteJSON(spoonMsg)
        }
    }()

    // Agent -> Browser goroutine
    go func() {
        defer cancel()
        for {
            _, msg, err := agentConn.ReadMessage()
            if err != nil { return }
            var event SpoonBotEvent
            json.Unmarshal(msg, &event)
            frontendEvent := h.translator.Translate(event)
            if frontendEvent != nil {
                browserConn.WriteJSON(frontendEvent)
                if frontendEvent.Type == "result" {
                    h.db.SaveMessage(ctx, chatID, "assistant", frontendEvent.Content)
                }
            }
        }
    }()

    <-ctx.Done()
}
```

#### 2c. Confirmation flow relay

When spoon-bot requests user confirmation, relay through the WebSocket proxy:

```
spoon-bot sends: {"event":"confirm.request", "data":{"request_id":"cfm_xxx", ...}}
  -> Go translates to: {"type":"confirmation", "request_id":"cfm_xxx", ...}
  -> Browser shows dialog
  -> User clicks approve/reject
  -> Browser sends: {"type":"confirm_response", "request_id":"cfm_xxx", "approved":true}
  -> Go translates to: {"type":"request", "method":"confirm.respond",
                         "params":{"request_id":"cfm_xxx", "approved":true}}
  -> Forward to spoon-bot
```

No state management needed in Go -- pure relay. Spoon-bot manages the
confirmation future internally.

**Deliverable**: Can chat with spoon-bot through the Go WebSocket proxy.

### Phase 3: Frontend MVP (5-8 days)

**Goal**: Minimal React UI for chat, file browsing, and terminal.

#### 3a. Tech stack
- React 18 + TypeScript
- Tailwind CSS (fast styling)
- Vite (bundler)
- zustand or React context (state management)
- xterm.js (terminal)
- Monaco Editor (file viewer, optional)

#### 3b. Pages and components

```
/login                    # Email + password
/chats                    # Chat list sidebar + main area
/chats/:id                # Active chat view

Components:
  ChatList                # Sidebar: list of chats, new chat button
  ChatView                # Main chat area
    MessageList           # Scrollable message history
    MessageInput          # Text input + send button
    ToolCallDisplay       # Collapsible tool call/result cards
    ConfirmationDialog    # Approve/reject agent actions
  FileExplorer            # Left panel: file tree
    FileTree              # Recursive tree nodes
    FileViewer            # Right panel: file content (Monaco or <pre>)
  Terminal                # xterm.js terminal
  SandboxControls         # Stop/Resume/Destroy buttons, status indicator
  Settings                # LLM provider config, API keys
```

#### 3c. WebSocket integration

```typescript
// Chat WebSocket
const ws = new WebSocket(`ws://backend/ws/chat/${chatId}`);
ws.onmessage = (event) => {
  const data = JSON.parse(event.data);
  switch (data.type) {
    case "thinking":      setThinking(true); break;
    case "assistant_text": appendText(data.text); break;
    case "tool_started":  addToolCall(data.tool); break;
    case "tool_completed": updateToolCall(data.tool); break;
    case "result":        finishMessage(data.content); break;
    case "confirmation":  showConfirmDialog(data); break;
    case "error":         showError(data.message); break;
  }
};

// Terminal WebSocket
const termWs = new WebSocket(`ws://backend/ws/terminal/${chatId}`);
const term = new Terminal();
term.onData((data) => termWs.send(data));
termWs.onmessage = (event) => term.write(event.data);
```

**Deliverable**: Working web UI where users can chat, browse files, use terminal.

### Phase 4: Terminal + File Browser (3-4 days)

**Goal**: Full PTY terminal and file operations.

#### 4a. Terminal relay (Go)

Terminal needs a streaming bidirectional channel between browser (xterm.js)
and sandbox PTY. Two options for the Modal PTY:

**Option A**: Go dials the sandbox tunnel URL for a PTY WebSocket endpoint.
Requires spoon-bot or a helper process to expose a PTY WebSocket inside
the sandbox (e.g., ttyd or gotty).

**Option B**: Go calls Python sidecar gRPC with a streaming RPC for PTY.
The sidecar runs `sandbox.exec(pty=True)` and streams stdin/stdout over gRPC.

**Chosen: Option A** -- run `ttyd` (or `gotty`) inside the sandbox image,
exposed on a second port (e.g., 8081). Go backend proxies the browser
WebSocket directly to ttyd's WebSocket. This avoids streaming PTY bytes
through gRPC.

```go
// handler/ws_terminal.go
func (h *TerminalWSHandler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
    chatID := chi.URLParam(r, "chatID")
    chat, _ := h.db.GetChat(r.Context(), chatID)

    browserConn, _ := h.upgrader.Upgrade(w, r, nil)
    defer browserConn.Close()

    // ttyd runs inside sandbox on port 8081
    ttydURL := strings.Replace(chat.TunnelURL, ":8080", ":8081", 1)
    ttydURL = strings.Replace(ttydURL, "https://", "wss://", 1) + "/ws"
    sandboxConn, _, _ := websocket.DefaultDialer.Dial(ttydURL, nil)
    defer sandboxConn.Close()

    // Bidirectional byte relay (two goroutines)
    go io.Copy(wsWriter{browserConn}, wsReader{sandboxConn})
    io.Copy(wsWriter{sandboxConn}, wsReader{browserConn})
}
```

Add `ttyd` to sandbox image: `apt-get install -y ttyd` and start alongside
spoon-bot Gateway in the entrypoint.

#### 4b. File operations (Go, running + stopped)

```go
// handler/files.go
func (h *FilesHandler) ListFiles(w http.ResponseWriter, r *http.Request) {
    chat, _ := h.db.GetChat(r.Context(), chi.URLParam(r, "chatID"))

    if chat.SandboxStatus == "running" {
        // Running: exec "find" inside sandbox via sidecar
        resp, _ := h.sidecar.ExecCommand(ctx, &pb.ExecRequest{
            SandboxId: chat.SandboxID,
            Command:   `find /home/user -maxdepth 5 -printf '%p\t%y\t%s\t%T@\n'`,
        })
        files := parseFindOutput(resp.Stdout)
        json.NewEncoder(w).Encode(files)
    } else if chat.SandboxStatus == "stopped" {
        // Stopped: read from Volume via sidecar
        resp, _ := h.sidecar.ListFilesOffline(ctx, &pb.ListFilesRequest{
            VolumeName: chat.VolumeName,
            Path:       "/",
            Recursive:  true,
        })
        json.NewEncoder(w).Encode(resp.Entries)
    }
}
```

**Deliverable**: Terminal and file browser work in both running and stopped states.

### Phase 5: Persistence + Lifecycle (3-4 days)

**Goal**: Stop/resume works end-to-end, idle timeout handled transparently.

#### 5a. Idle timeout handling

Modal's `idle_timeout` terminates the sandbox when idle. We need to detect
this and auto-snapshot before the sandbox dies:

**Option A**: Periodic heartbeat (simpler, chosen for MVP)
- Backend pings sandbox every 30s via `sandbox.poll()`
- When `poll()` returns non-None (terminated), trigger auto-snapshot
- Issue: might miss the window -- sandbox already dead, no snapshot possible

**Option B**: Pre-termination hook (more robust, Phase 2)
- Run a watchdog process inside sandbox that detects idle
- Watchdog calls rsync + signals backend before timeout expires

For MVP, use **Option A** with a generous `idle_timeout=7200` (2h) and rely
on explicit stop from UI. Auto-snapshot on detected termination is best-effort.

#### 5b. 24h lifetime handling

Modal sandboxes have a hard 24h limit. Strategy:
1. Set `timeout=86400` (24h)
2. Backend tracks creation time in Chat model
3. At 23h mark, proactively snapshot and notify user
4. If user is active, auto-resume from snapshot (brief interruption)
5. If user is idle, just stop and wait for manual resume

#### 5c. Volume cleanup

When a chat is destroyed, Go backend calls sidecar:
```go
// Go handler
func (h *ChatHandler) DeleteChat(w http.ResponseWriter, r *http.Request) {
    chat, _ := h.db.GetChat(ctx, chatID)
    h.sidecar.DestroySandbox(ctx, &pb.DestroyRequest{
        SandboxId:  chat.SandboxID,
        VolumeName: chat.VolumeName,
    })
    h.db.UpdateChatStatus(ctx, chatID, "destroyed")
}
```

Python sidecar handles Modal cleanup:
```python
async def DestroySandbox(self, request, context):
    if request.sandbox_id:
        sb = await modal.Sandbox.from_id.aio(request.sandbox_id)
        await sb.terminate.aio()
    if request.volume_name:
        modal.Volume.objects.delete(request.volume_name, allow_missing=True)
    return sandbox_pb2.DestroyResponse()
```

**Deliverable**: Full stop/resume lifecycle, idle handling, volume cleanup.

### Phase 6: Configuration + Polish (2-3 days)

**Goal**: User settings, LLM provider config, error handling.

#### 6a. Settings schema (SQL)

```sql
-- migrations/002_user_settings.up.sql
CREATE TABLE user_settings (
    user_id UUID PRIMARY KEY REFERENCES users(id),
    llm_provider VARCHAR(32) NOT NULL DEFAULT 'anthropic',
    llm_api_key VARCHAR(255),
    llm_model VARCHAR(128) NOT NULL DEFAULT 'claude-sonnet-4-20250514',
    modal_api_key VARCHAR(255) NOT NULL,
    sandbox_cpu INT NOT NULL DEFAULT 2,
    sandbox_memory_mb INT NOT NULL DEFAULT 4096,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

#### 6b. Spoon-bot env injection

Go backend reads user settings, passes env vars to sidecar in CreateRequest:

```go
envVars := map[string]string{}
switch settings.LLMProvider {
case "anthropic":
    envVars["ANTHROPIC_API_KEY"] = settings.LLMApiKey
case "openai":
    envVars["OPENAI_API_KEY"] = settings.LLMApiKey
case "deepseek":
    envVars["DEEPSEEK_API_KEY"] = settings.LLMApiKey
}
envVars["SPOON_BOT_DEFAULT_MODEL"] = settings.LLMModel

resp, err := h.sidecar.CreateSandbox(ctx, &pb.CreateRequest{
    ChatId:   chatID,
    Cpu:      int32(settings.SandboxCPU),
    MemoryMb: int32(settings.SandboxMemoryMB),
    EnvVars:  envVars,
})
```

Python sidecar passes env_vars directly to `modal.Sandbox.create(env=...)`.

**Deliverable**: Users can configure LLM provider/model, system is production-ready.

## 6. Container Images

### 5a. Sandbox image (runs inside Modal)

```dockerfile
FROM python:3.12-slim

# System deps
RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl tmux rsync openssh-client build-essential ttyd \
    && rm -rf /var/lib/apt/lists/*

# Node.js (for MCP servers that use npx)
RUN curl -fsSL https://deb.nodesource.com/setup_20.x | bash - \
    && apt-get install -y nodejs

# spoon-bot with gateway extra
RUN pip install --no-cache-dir \
    "spoon-bot[gateway] @ git+https://github.com/XSpoonAi/spoon-bot.git"

# Create non-root user
RUN useradd -m -s /bin/bash user
USER user
WORKDIR /home/user

# Default workspace structure
RUN mkdir -p .spoon-bot/workspace/memory .spoon-bot/workspace/skills

EXPOSE 8080 8081

# Entrypoint: start both spoon-bot Gateway and ttyd for terminal
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
CMD ["/usr/local/bin/entrypoint.sh"]
```

```bash
#!/bin/bash
# entrypoint.sh
ttyd -p 8081 -W bash &
exec spoon-bot --mode gateway --host 0.0.0.0 --port 8080
```

### 5b. Python sidecar image

```dockerfile
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
EXPOSE 50051
CMD ["python", "server.py"]
```

`requirements.txt`: `modal`, `grpcio`, `grpcio-tools`, `protobuf`

## 7. Spoon-bot Gateway Startup Sequence

Inside the Modal sandbox, spoon-bot Gateway must be running before the
backend can proxy WebSocket connections. Startup sequence:

```
1. Modal creates sandbox from image (or snapshot)
2. Sandbox entrypoint starts spoon-bot Gateway
3. Gateway binds to 0.0.0.0:8080
4. Backend polls sandbox.tunnels()[8080] until available (retry with backoff)
5. Backend marks sandbox as "running"
6. Browser connects via backend WebSocket proxy
```

Health check in Python sidecar (called during Create/Resume):
```python
async def _wait_for_gateway(self, sandbox, timeout=60):
    tunnels = sandbox.tunnels(timeout=timeout)
    url = tunnels[8080].url + "/docs"  # FastAPI docs endpoint
    async with aiohttp.ClientSession() as session:
        for _ in range(30):
            try:
                async with session.get(url) as resp:
                    if resp.status == 200:
                        return tunnels[8080].url
            except Exception:
                pass
            await asyncio.sleep(2)
    raise TimeoutError("spoon-bot Gateway failed to start")
```

The tunnel URL is returned to Go backend in the gRPC response and cached
in the `chats.tunnel_url` column for WebSocket proxy connections.

## 8. Risks and Mitigations

| Risk | Impact | Mitigation |
|------|--------|------------|
| Spoon-bot Gateway instability | Chat breaks, lost messages | Pin version, add reconnection logic, message buffering |
| Spoon-bot API changes | Adapter breaks | Pin git commit hash, integration tests |
| Modal snapshot timeout (55s) | Large rootfs changes fail to snapshot | Monitor snapshot sizes, warn users about large installs |
| Modal 24h sandbox limit | User loses context | Auto-snapshot at 23h, transparent resume |
| WebSocket proxy complexity | Connection drops, race conditions | Heartbeat pings, reconnection with exponential backoff |
| Volume data loss | User files lost | Volume is durable storage, but add periodic rsync to volume while running |

## 9. Effort Summary

| Phase | Scope | Language | Days |
|-------|-------|----------|------|
| Phase 1: Foundation | Go backend + Python sidecar + gRPC + DB + Modal lifecycle | Go, Python, Proto | 6-8 |
| Phase 2: Agent Proxy | Go WebSocket relay + event translation | Go | 3-5 |
| Phase 3: Frontend MVP | React chat + file browser + terminal UI | TypeScript | 5-8 |
| Phase 4: Terminal + Files | ttyd proxy + file ops (running + stopped) | Go | 3-4 |
| Phase 5: Persistence | Stop/resume + idle handling + cleanup | Go, Python | 3-4 |
| Phase 6: Config + Polish | Settings, LLM config, error handling | Go, TypeScript | 2-3 |
| **Total** | | | **22-32 days** |

### Effort by language

| Language | Components | Approx Lines |
|----------|-----------|-------------|
| Go | HTTP server, WebSocket proxy, terminal relay, DB, auth | ~3,000-4,000 |
| Python | Modal sidecar (gRPC server, Modal SDK calls) | ~300-500 |
| TypeScript | React frontend | ~3,000-5,000 |
| Protobuf | gRPC service definition | ~100 |
| SQL | Migrations | ~50 |

## 10. MVP Acceptance Criteria

A working demo where:

1. User creates a new chat -> Modal sandbox starts with spoon-bot
2. User sends "install mysql-client and check the version" -> spoon-bot runs
   `apt install mysql-client` and `mysql --version`
3. User stops the sandbox -> snapshot captured
4. User resumes the sandbox -> `mysql --version` still works (rootfs preserved)
5. User can browse files when sandbox is stopped (via Volume)
6. User can open a terminal and run commands interactively
7. User can configure their LLM provider and API key

## 11. What Comes After MVP

| Enhancement | When |
|------------|------|
| Multiple concurrent sandboxes per user | After MVP validation |
| Snapshot management (named snapshots, rollback) | After MVP validation |
| VS Code in browser (OpenVSCode Server) | v2 |
| VNC browser control | v2 |
| Port forwarding / web preview | v2 |
| Multi-user auth (OAuth, SSO) | v2 |
| Usage metering and billing | v2 |
| Periodic auto-save to Volume while running | v2 |
