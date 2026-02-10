---
title: "Claudex + Modal Persistent Sandbox Proposal"
---

## 1. Problem Statement

We need per-user sandbox containers with full filesystem persistence: system
packages installed via `apt install mysql-client` must survive sandbox
stop/start cycles. Files must be accessible when sandbox is stopped.

The original K8s+S3 proposal (`claude-notes/k8s-s3-sandbox-mvp-proposal.md`)
solves this with custom pod lifecycle management + S3 snapshots. This proposal
evaluates whether Claudex + Modal can achieve the same goals with less effort
and operational burden.

## 2. Feasibility Assessment

### Can Claudex+Modal replace K8s+S3?

**Yes, with extensions.** Claudex already provides 90% of what K8s+S3 would
need to be built from scratch. The remaining 10% requires extending the
existing `ModalSandboxProvider`.

### What Claudex provides out of the box

| Capability | K8s Build Effort | Claudex |
|------------|-----------------|---------|
| Web UI + Chat | 4-6 weeks | Done |
| VS Code in browser | 1-2 weeks | Done |
| Full PTY terminal | 1 week | Done |
| VNC browser control | 1 week | Done |
| Multi-AI provider | 2-3 weeks | Done |
| Claude CLI in sandbox | 1-2 weeks | Done |
| File explorer/ops | 1 week | Done |
| Checkpoint/restore ($HOME) | 1 week | Done |
| Auth, secrets, scheduling | 2 weeks | Done |
| Port forwarding/preview | 3 days | Done |
| **Total saved** | **~20-30 weeks** | |

## 3. Gap Analysis

Three gaps exist between current Claudex+Modal and K8s+S3 goals:

### Gap 1: Full Rootfs Persistence (HIGH)

**K8s approach**: `find -newer marker | tar cf` captures writes to `/usr/bin`,
`/var/lib/dpkg`, `/etc` from `apt install`. Custom, fragile (race conditions,
symlink edge cases, special files).

**Current Claudex**: Checkpoints use rsync within `$HOME` only
(`constants.py:29` `CHECKPOINT_BASE_DIR = "/home/user/.checkpoints"`).
System-level changes are lost on sandbox deletion.

**Modal solution**: `sb.snapshot_filesystem()` captures the **full filesystem
diff from base image** at the container layer. Returns a `modal.Image` object.

```python
image = sb.snapshot_filesystem()    # captures ALL changes including /usr/bin
image_id = image.object_id          # "im-abc123" -- store in DB
# later...
restored = modal.Image.from_id(image_id)
sb2 = modal.Sandbox.create(image=restored, app=app)  # sub-second restore
```

This is **strictly superior** to `find -newer` + tar:
- Layer-level diff vs file-level scan (faster, no race conditions)
- No special-file handling needed (`/proc`, `/sys` excluded at container layer)
- Sub-second restore vs tar extraction
- Snapshots persist indefinitely

### Gap 2: Stop/Start Lifecycle (MEDIUM)

**K8s approach**: Explicit stop (tar rootfs + upload S3 + delete pod) and start
(download S3 + untar + create pod).

**Current Claudex**: No stop/start concept. Sandboxes are created fresh per
chat (`sandbox.py:154`) and deleted when done (`sandbox.py:157-170`). The
`Chat` model stores `sandbox_id` but has no "paused" state.

**Modal solution**: Snapshot filesystem on stop, create from snapshot on resume.

```python
# Stop
image = sb.snapshot_filesystem()
store_snapshot_id(chat_id, image.object_id)  # persist to DB
sb.terminate()

# Resume
image = modal.Image.from_id(get_snapshot_id(chat_id))
sb = modal.Sandbox.create(image=image, app=app, idle_timeout=3600)
```

**Note**: Modal sandboxes have a 24h max lifetime. For long-lived sandboxes,
use `idle_timeout` to auto-terminate after inactivity, then restore from
snapshot on next access.

### Gap 3: File Access When Stopped (MEDIUM)

**K8s approach**: Individual files stored as S3 objects, readable via
pre-signed URLs when pod is stopped.

**Current Claudex**: `ModalSandboxProvider.read_file()` requires a running
sandbox (`modal_provider.py:253-271`, calls `sandbox.open()`).

**Modal solution**: Mount a `modal.Volume` per sandbox. Sync `$HOME` to volume
before termination. Use `vol.read_file()` for offline access.

```python
vol = modal.Volume.from_name(f"sandbox-{chat_id}", create_if_missing=True)

# Create sandbox with volume mounted
sb = modal.Sandbox.create(
    app=app, image=image,
    volumes={"/persist": vol}
)

# Before termination, sync home to volume
sb.exec("bash", "-c", "rsync -a /home/user/ /persist/").wait()
vol.commit()  # flush writes
sb.terminate()

# Read files when stopped (no running sandbox needed)
data = b""
for chunk in vol.read_file("project/main.py"):
    data += chunk
```

## 4. Proposed Architecture

### Data Flow

```
User Action          Claudex Backend              Modal
-----------          ---------------              -----
Create Chat  ------> create_sandbox() ----------> Sandbox.create(image=base)
                     initialize_sandbox()          Mount Volume at /persist
                     store sandbox_id in Chat

Use Sandbox  ------> execute_command()  ----------> sandbox.exec()
                     write_file()                   sandbox.open()
                     create_pty()                   sandbox.exec(pty=True)

Stop/Pause   ------> stop_sandbox()     ----------> rsync $HOME -> /persist
                     snapshot_filesystem()          vol.commit()
                     store snapshot_image_id        snapshot_filesystem()
                     terminate sandbox              sb.terminate()

Read File    ------> read_file_offline() ---------> vol.read_file()
(stopped)            (route via sandbox state)

Resume       ------> resume_sandbox()   ----------> Image.from_id(snapshot_id)
                     create from snapshot           Sandbox.create(image=...)
                     mount same volume              Mount same Volume
                     update sandbox_id              Return new sandbox_id
```

### DB Schema Changes

Add to `Chat` model (`models/db_models/chat.py`):

```python
class Chat(Base):
    # existing fields...
    sandbox_id: Mapped[str] = mapped_column(String(128), nullable=False)
    sandbox_provider: Mapped[str] = mapped_column(String(32), ...)
    # new fields:
    sandbox_status: Mapped[str] = mapped_column(
        String(16), default="running", server_default="running", nullable=False
    )  # running | stopped | destroyed
    snapshot_image_id: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )  # Modal Image object_id for rootfs restore
    volume_name: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )  # Modal Volume name for offline file access
```

### Provider Changes

Extend `ModalSandboxProvider` (`sandbox_providers/modal_provider.py`):

```python
class ModalSandboxProvider(SandboxProvider):
    # Override base rsync checkpoint with Modal-native snapshot
    async def create_checkpoint(self, sandbox_id: str, checkpoint_id: str) -> str:
        sandbox = await self._get_sandbox(sandbox_id)
        image = sandbox.snapshot_filesystem()
        # Return image.object_id as the checkpoint identifier
        return image.object_id

    async def restore_checkpoint(self, sandbox_id: str, checkpoint_id: str) -> bool:
        # checkpoint_id is actually an image object_id from snapshot_filesystem
        image = modal.Image.from_id(checkpoint_id)
        app = await self._get_app()
        new_sandbox = await modal.Sandbox.create.aio(
            app=app, image=image, cpu=2, memory=4096,
            encrypted_ports=DOCKER_AVAILABLE_PORTS,
        )
        new_id = str(new_sandbox.object_id)
        self._active_sandboxes[new_id] = new_sandbox
        return True

    async def stop_sandbox(self, sandbox_id: str) -> str:
        """Snapshot filesystem and terminate. Returns snapshot image_id."""
        sandbox = await self._get_sandbox(sandbox_id)
        # Sync home to persistent volume first
        await self.execute_command(sandbox_id,
            "rsync -a --delete /home/user/ /persist/")
        # Full filesystem snapshot (captures apt installs etc)
        image = sandbox.snapshot_filesystem()
        await sandbox.terminate.aio()
        del self._active_sandboxes[sandbox_id]
        return image.object_id

    async def resume_sandbox(
        self, snapshot_image_id: str, volume_name: str
    ) -> str:
        """Create new sandbox from snapshot. Returns new sandbox_id."""
        app = await self._get_app()
        image = modal.Image.from_id(snapshot_image_id)
        vol = modal.Volume.from_name(volume_name)
        sandbox = await modal.Sandbox.create.aio(
            app=app, image=image, cpu=2, memory=4096,
            encrypted_ports=DOCKER_AVAILABLE_PORTS,
            volumes={"/persist": vol},
            idle_timeout=3600,
        )
        new_id = str(sandbox.object_id)
        self._active_sandboxes[new_id] = sandbox
        return new_id

    async def read_file_offline(
        self, volume_name: str, path: str
    ) -> FileContent:
        """Read file from Volume when sandbox is stopped."""
        vol = modal.Volume.from_name(volume_name)
        normalized = self.normalize_path(path).lstrip("/home/user/")
        data = b""
        for chunk in vol.read_file(normalized):
            data += chunk
        content, is_binary = self._encode_file_content(path, data)
        return FileContent(path=path, content=content, type="file",
                          is_binary=is_binary)
```

### Sandbox Creation Changes

Modify sandbox creation to attach a Volume:

```python
async def create_sandbox(self) -> str:
    app = await self._get_app()
    image = modal.Image.from_registry(settings.DOCKER_IMAGE)
    volume_name = f"sandbox-{uuid.uuid4().hex[:12]}"
    vol = modal.Volume.from_name(volume_name, create_if_missing=True)

    sandbox = await modal.Sandbox.create.aio(
        app=app, image=image,
        timeout=SANDBOX_DEFAULT_TIMEOUT,
        cpu=2, memory=4096,
        encrypted_ports=DOCKER_AVAILABLE_PORTS,
        volumes={"/persist": vol},
        idle_timeout=3600,
    )
    sandbox_id = str(sandbox.object_id)
    self._active_sandboxes[sandbox_id] = sandbox
    # Caller must store volume_name in Chat model
    return sandbox_id
```

## 5. Cost Comparison (100 users, 50% active)

| Component | K8s+S3 (Claimed) | K8s+S3 (Realistic) | Modal |
|-----------|-------------------|--------------------|----|
| Compute | Included | ~$100-200/mo | ~$282/mo |
| Storage | $52/mo (EBS+S3) | $52/mo | ~$15/mo (Volumes) |
| Control plane | Not counted | $73/mo (EKS) | $0 |
| Ops overhead | Not counted | 0.5-1.0 FTE | 2-4 hrs/month |
| **Per-user** | **$1.50-2.50** | **$5-10** | **~$3.12** |

Assumptions: 2 CPU, 4GB RAM per sandbox, 50 users active avg 2h/day.

Modal is cheaper when hidden K8s costs (EKS control plane, ops time, ALB,
networking) are included honestly.

## 6. Security Comparison

| Aspect | K8s Proposal | Modal |
|--------|-------------|-------|
| Runtime | Standard `runc` | **gVisor** (kernel syscall interception) |
| Network | Not addressed | Isolated by default |
| Config needed | seccomp, AppArmor, NetworkPolicy | **Zero** |
| Compliance | DIY | SOC2 |

Modal is categorically more secure with zero configuration.

## 7. Operational Overhead

| Task | K8s+S3 | Claudex+Modal |
|------|--------|--------------|
| Cluster management | Quarterly upgrades | N/A |
| Node autoscaling | Ongoing tuning | N/A |
| Networking | VPC, SG, ingress | N/A |
| Storage lifecycle | S3 policies | Volume cleanup cron |
| Container CI/CD | Pipeline | `docker compose pull` |
| On-call | Yes | No |
| **Estimate** | **0.5-1.0 FTE** | **2-4 hrs/month** |

## 8. Scope

### What to Build

1. Override `create_checkpoint` / `restore_checkpoint` in
   `ModalSandboxProvider` to use `snapshot_filesystem()` instead of rsync
2. Add `stop_sandbox()` / `resume_sandbox()` methods
3. Mount persistent `modal.Volume` per sandbox
4. Add `read_file_offline()` for file access when stopped
5. Add `sandbox_status`, `snapshot_image_id`, `volume_name` columns to `Chat`
6. Add API endpoints: `POST /sandbox/{id}/stop`, `POST /sandbox/{id}/resume`
7. Wire frontend stop/resume buttons
8. Add Volume cleanup for deleted chats

### What NOT to Build

- K8s cluster, pod management, S3 sync (Modal handles all infrastructure)
- Custom rootfs diff logic (Modal's `snapshot_filesystem()` replaces it)
- Sidecar containers (Modal has native file I/O)
- Database-less state management (Claudex already has PostgreSQL)
- CLI tool (Claudex has full web UI)

### Estimated Effort

| Task | Effort |
|------|--------|
| Provider extension (snapshot, stop, resume) | 1 day |
| DB migration + Chat model changes | 0.5 day |
| API endpoints (stop/resume/offline-read) | 0.5 day |
| Frontend stop/resume UI | 0.5 day |
| Volume lifecycle (cleanup on delete) | 0.5 day |
| Testing and edge cases | 1 day |
| **Total** | **~4 days** |

## 9. Known Limitations

1. **24h sandbox max lifetime**: Modal sandboxes terminate after 24h. Use
   `idle_timeout` + auto-snapshot to handle this transparently.

2. **Snapshot is synchronous**: `snapshot_filesystem()` blocks briefly (default
   55s timeout). For large diffs (e.g. CUDA install), may need increased
   timeout.

3. **Volume storage costs**: ~$0.35/GB/month. Need cleanup policy for
   abandoned sandboxes (delete volume when chat is hard-deleted).

4. **No GPU + snapshot combo**: Modal sandboxes with snapshots enabled cannot
   use GPUs. Not a concern for our use case (coding agents, not ML training).

5. **Modal is cloud-only**: No on-prem/air-gapped option. If this is required,
   K8s becomes necessary.

6. **Concurrency limits**: Starter plan allows 100 containers. Team plan
   allows 1,000. Enterprise for more.

## 10. When to Reconsider K8s

| Trigger | Threshold |
|---------|-----------|
| Concurrent active sandboxes | >500 (Modal costs exceed ~$3K/mo) |
| On-prem requirement | Any |
| Custom kernel modules | Any |
| Air-gapped deployment | Any |

Below these thresholds, Modal is the better choice for cost, security,
operational simplicity, and time-to-value.

## 11. Decision

**Recommendation**: Use Claudex + Modal. Extend `ModalSandboxProvider` with
persistence features. Retire the K8s+S3 proposal for now.

**Rationale**:
- 20-30 weeks of existing Claudex work reused for free
- 4 days of extension work vs 3-6 weeks K8s build
- Zero operational burden vs 0.5-1.0 FTE ongoing
- Better security (gVisor) with zero config
- `snapshot_filesystem()` is strictly superior to `find -newer` + tar
- Competitive cost at our scale

**Deferred**: K8s+S3 approach remains valid for future on-prem or 500+ user
scenarios. The original proposal is preserved in
`claude-notes/k8s-s3-sandbox-mvp-proposal.md`.

## Appendix A: How Claudex Interacts with Modal

Claudex uses the official `modal` Python SDK (`modal` in
`backend/requirements.txt`). Two integration layers exist:

### Sandbox Provider Layer (lifecycle + file ops)

`ModalSandboxProvider` (`sandbox_providers/modal_provider.py`) manages the
full sandbox lifecycle via Modal SDK objects:

| Operation | Modal SDK Call | Location |
|-----------|---------------|----------|
| Create sandbox | `modal.Sandbox.create.aio(app, image, cpu, memory, encrypted_ports)` | `modal_provider.py:99-107` |
| Reconnect by ID | `modal.Sandbox.from_id.aio(sandbox_id)` | `modal_provider.py:140-141` |
| Execute command | `sandbox.exec.aio("bash", "-c", command)` | `modal_provider.py:198-205` |
| Read file | `sandbox.open(path, "rb")` | `modal_provider.py:261` |
| Write file | `sandbox.open(path, "wb")` | `modal_provider.py:250` |
| PTY terminal | `sandbox.exec.aio("bash", "-c", "tmux ...", pty=True)` | `modal_provider.py:284-289` |
| Port forwarding | `sandbox.tunnels()` | `modal_provider.py:383` |
| Terminate | `sandbox.terminate.aio()` | `modal_provider.py:166` |

### Transport Layer (Claude CLI execution)

`ModalSandboxTransport` (`transports/modal.py`) runs the Claude CLI **inside**
the Modal sandbox and streams its JSON output:

```python
# transports/modal.py:50-70
self._sandbox = await modal.Sandbox.from_id.aio(self._sandbox_id)
self._process = await self._sandbox.exec.aio(
    "runuser", "-u", "user", "--", "bash", "-c",
    f"cd {cwd} && {claude_cli_command}",
    env=envs
)
# streams JSON from Claude CLI stdout
async for line in self._process.stdout:
    await self._stdout_queue.put(line)
```

### Authentication

Modal API key stored as `TOKEN_ID:TOKEN_SECRET`, split and set as env vars
(`modal_provider.py:76-82`):

```python
os.environ["MODAL_TOKEN_ID"] = token_id
os.environ["MODAL_TOKEN_SECRET"] = token_secret
```

### SDK Objects Used vs Available

| SDK Object | Used Today | Available for Persistence |
|------------|-----------|--------------------------|
| `modal.App` | Yes (`modal_provider.py:87`) | -- |
| `modal.Sandbox` | Yes (throughout) | -- |
| `modal.Image.from_registry()` | Yes (`modal_provider.py:97`) | -- |
| `sandbox.exec()` | Yes (commands, PTY, CLI) | -- |
| `sandbox.open()` | Yes (file read/write) | -- |
| `sandbox.tunnels()` | Yes (port forwarding) | -- |
| `sandbox.terminate()` | Yes (cleanup) | -- |
| `Sandbox.from_id()` | Yes (reconnect) | -- |
| `snapshot_filesystem()` | **Not yet used** | Full rootfs persistence |
| `modal.Image.from_id()` | **Not yet used** | Restore from snapshot |
| `modal.Volume` | **Not yet used** | Offline file access |
| `vol.read_file()` | **Not yet used** | Read files when stopped |
| `vol.listdir()` | **Not yet used** | List files when stopped |

## Appendix B: File Tree and Content Rendering

### File Tree Rendering Flow

The file tree is built by running `find` inside the sandbox container. The
full chain:

```
Modal Sandbox
  |  sandbox.exec("bash", "-c", "find /home/user ... -printf '%p\t%y\t%s\t%T@\n'")
  v
SandboxProvider.list_files()                       base.py:200
  |  parses find stdout -> FileMetadata[] (flat list)
  v
SandboxService.get_files_metadata()                sandbox.py:372
  |  unwraps dataclasses to plain dicts
  v
GET /api/v1/sandbox/{id}/files/metadata            sandbox.py(endpoint):108
  v
sandboxService.getSandboxFilesMetadata()           sandboxService.ts:37
  v
useFilesMetadataQuery()                            useSandboxQueries.ts:44
  v
useSandboxFiles()                                  useSandboxFiles.ts:13
  |  flat FileMetadata[] -> nested FileStructure[]
  |  via buildFileStructureFromSandboxFiles()      file.ts:159
  v
ChatPage -> Editor -> CodeView -> Tree -> Item (recursive)
```

**Frontend component hierarchy**:
- `ChatPage.tsx:67` -- calls `useSandboxFiles()`, passes to `<Editor>`
- `Editor.tsx:31` -- manages expanded folder state, passes to `<CodeView>`
- `CodeView.tsx:25` -- split panel: `<Tree>` (left) + `<View>` (right)
- `Tree.tsx:25` -- wraps items in `<FileTreeProvider>` context
- `Item.tsx:18` -- recursive tree node (folder chevrons, file icons)

### File Content Rendering Flow

When a user clicks a file, content is fetched and displayed:

```
User clicks file in Tree
  |  Item.tsx:33 -> onFileSelect(item)
  v
View.tsx:43-50 triggers useFileContentQuery()
  v
GET /api/v1/sandbox/{id}/files/content/{path}      sandbox.py(endpoint):119
  v
SandboxService.get_file_content()                   sandbox.py:385
  v
ModalSandboxProvider.read_file()                    modal_provider.py:253-271
  |  sandbox.open(path, "rb")
  |  _encode_file_content(): text -> UTF-8, binary -> base64
  v
Response: { path, content, type, is_binary }
  v
View.tsx renders one of two paths:
  +-- Monaco Editor (code files, default)           Content.tsx:54
  +-- FilePreview (previewable files)               FilePreview.tsx:35
       +-- MarkdownPreview   (.md)
       +-- CsvPreview        (.csv)
       +-- XlsxPreview       (.xlsx)
       +-- ImagePreview       (.jpg, .png, .gif, .webp, .svg)
       +-- HtmlPreview        (.html)
       +-- PowerPointPreview  (.pptx)
       +-- PDFPreview         (.pdf)
```

### Impact on Stopped Sandboxes

Both file tree and file content require a **running sandbox**:
- File tree: `sandbox.exec("find ...")` needs a running container
- File content: `sandbox.open(path)` needs a running container

When sandbox is stopped, **both break**. The fix from Gap 3 applies:

| Operation | Running Sandbox | Stopped Sandbox (proposed) |
|-----------|----------------|---------------------------|
| List files | `sandbox.exec("find ...")` | `vol.listdir(path, recursive=True)` |
| Read file | `sandbox.open(path, "rb")` | `vol.read_file(path)` |

The `SandboxService` layer would route based on `chat.sandbox_status`:

```python
async def get_files_metadata(self, sandbox_id, chat):
    if chat.sandbox_status == "running":
        return await self.provider.list_files(sandbox_id)  # existing
    elif chat.sandbox_status == "stopped" and chat.volume_name:
        return await self.provider.list_files_offline(chat.volume_name)

async def get_file_content(self, sandbox_id, file_path, chat):
    if chat.sandbox_status == "running":
        return await self.provider.read_file(sandbox_id, file_path)  # existing
    elif chat.sandbox_status == "stopped" and chat.volume_name:
        return await self.provider.read_file_offline(chat.volume_name, file_path)
```

No frontend changes needed -- the API response shape is identical regardless
of whether content comes from a running sandbox or a Volume.
