---
title: "K8s + S3 Sandbox MVP Proposal"
---

## 1. Problem Statement

Users need per-user sandbox containers running on Kubernetes where:

- Full filesystem state must persist, including system packages installed via `apt install mysql-client`
- State must survive pod recreation (stop -> start cycle)
- Files must be accessible both when sandbox is running and stopped
- Solution must be cost-effective for idle and active sandboxes

Current approaches fail to preserve rootfs changes: PVC-only solutions cannot capture writes to `/usr/bin`, `/var/lib/dpkg`, `/etc` that occur outside mounted volumes. EmptyDir loses everything on pod deletion. Custom images per user require registry integration complexity.

This proposal validates whether K8s pods + S3 snapshots can provide full filesystem persistence for sandbox workloads before committing to the larger Cypher Sandbox product.

## 2. Research Findings

### K8s Pod Management Options Evaluated

| Option | Verdict | Rationale |
|--------|---------|-----------|
| Bare pods + client-go | CHOSEN for MVP | Simplest implementation (~200 lines Go), no CRDs, direct control over lifecycle |
| kubernetes-sigs/agent-sandbox | Deferred | v0.1.1 alpha quality, no S3 support, valuable for production but premature for MVP |
| StatefulSet (replicas=1) | Rejected | Overkill for single-pod management, unwanted restart behavior |
| Jobs | Rejected | Terminate on completion, not suitable for long-running sandboxes |

### Storage Strategy Options

| Option | Verdict | Rationale |
|--------|---------|-----------|
| PVC (EBS) + S3 backup | CHOSEN | PVC for live work (fast), S3 for persistence (cheap idle) |
| EmptyDir + S3 sync | Alternative | Zero idle cost but slower restart (full restore from S3) |
| S3 CSI driver | Rejected | Not POSIX compliant, poor small-file performance, no rootfs support |

### Rootfs Preservation Options

Critical requirement: `apt install mysql-client` writes to `/usr/bin`, `/var/lib/dpkg`, `/etc` - all outside PVC mount. Standard PVC-only approaches cannot capture these changes.

| Option | Verdict | Rationale |
|--------|---------|-----------|
| Diff-based rootfs snapshot (find + tar) | CHOSEN for MVP | Simple implementation, works with any base image, ~50 lines of code |
| OverlayFS on PVC | Backlog | More robust, requires kernel support and complex mount setup |
| Container checkpoint (CRIU) | Backlog | K8s 1.30+ alpha feature, full process state preservation |
| Custom image per user | Backlog | Requires registry integration, slower iteration |

### File Access Options

| Option | Verdict | Rationale |
|--------|---------|-----------|
| Sidecar HTTP file server | CHOSEN for running state | Standard K8s pattern, low latency, used by Gitpod |
| Direct S3 reads | CHOSEN for stopped state | File-level reads when pod doesn't exist |
| kubectl exec + cat | Alternative | Higher latency, requires kubeconfig distribution |
| Shared PVC (RWM) | Rejected | EBS is ReadWriteOnce only, no multi-pod access |

### Real-World References

- **Gitpod**: Uses DaemonSet (`ws-daemon`) for filesystem snapshots + S3. Custom Workspace CRD with full state machine.
- **Coder**: Terraform-based provisioning, PVC per workspace, custom images.
- **kubernetes-sigs/agent-sandbox**: Official K8s SIG-Apps project, v0.1.1 alpha, CRD-based but no S3 integration yet.

## 3. Architecture

### Stop Flow

1. **CLI execs into workspace container**: Run `find / -newer /SANDBOX_CREATED_MARKER` to identify changed files since image creation, excluding `/proc`, `/sys`, `/dev`, `/workspace`, `/tmp`. Tar results to `/workspace/.sandbox/rootfs-diff.tar.gz` on shared PVC.
2. **CLI calls sidecar POST /sync**: Sidecar uploads `rootfs-diff.tar.gz` to S3, then syncs `/workspace/*` as individual files (excluding `.sandbox/` metadata directory).
3. **Sidecar returns 200**: Sync completes atomically. On failure, return error and abort - no pod deletion.
4. **CLI deletes pod**: PVC retained as fast-path cache for quick restart.

### Start Flow

1. **CLI creates pod with init container**: Pod spec includes init container using sidecar image.
2. **Init container downloads from S3**:
   - `rootfs-diff.tar.gz` -> `/workspace/.sandbox/rootfs-diff.tar.gz`
   - workspace files -> `/workspace/` (if PVC was cleared/empty)
3. **Workspace entrypoint executes**:
   - Check for `/workspace/.sandbox/rootfs-diff.tar.gz`
   - If exists: extract over root filesystem (`tar xzf -C /`)
   - Remove tar file
   - Exec into `/bin/bash`
4. **Container starts**: All packages and files restored, ready for work.

### Key Design Decisions

**Sidecar cannot access workspace rootfs**: In K8s, sidecar and workspace are separate containers with separate filesystems. The sidecar cannot access the workspace container's rootfs. Therefore:
- Rootfs diff (find + tar) runs INSIDE workspace container via `kubectl exec`
- Tar written to shared PVC (`/workspace/.sandbox/`)
- Sidecar uploads from PVC to S3
- Workspace file sync runs from sidecar (it shares `/workspace` PVC mount)

**PVC retained on stop**: Fast restart path. Full `destroy` command for cleanup.

**State derived from K8s + S3**: No database. Status computed from pod existence + S3 prefix check.

**File-level S3 sync**: Individual files uploaded, readable directly from S3 when stopped. No tar archive for workspace files.

**Rootfs diff as single tar.gz**: Simplifies extraction on restore. Alternative OverlayFS deferred to backlog.

### S3 Path Convention

```
s3://{bucket}/sandboxes/{name}/
  rootfs-diff.tar.gz
  workspace/
    test.txt
    sub/deep.txt
```

The `workspace/` prefix contains individual files synced from `/workspace` directory. The `rootfs-diff.tar.gz` contains changes to the container's root filesystem outside the PVC mount.

## 4. Scope

### In Scope
- Pod lifecycle management (create, stop, start, destroy)
- Full rootfs preservation (diff-based snapshot)
- S3 sync (upload and download)
- File access via sidecar HTTP (running) and S3 direct reads (stopped)
- CLI tool with all operations: create/stop/start/destroy/status/ls/cat/exec
- Acceptance test validating full lifecycle

### Out of Scope
- Frontend, authentication, WebSocket
- Database or external state store
- Multi-user concurrency or locking
- Security hardening (gVisor, Kata, network policies, seccomp)
- CI/CD pipeline or automated image publishing
- Interactive terminal (PTY) - exec is single-command only
- Incremental sync, manifests, checksums
- Automatic retry on failures
- Periodic S3 backup while running
- PVC garbage collection automation

## 5. Known Limitations

These are documented but NOT solved in the MVP:

1. **Timestamp precision**: `find -newer` may miss files modified at the exact same second as the marker file.
2. **Deleted base files not tracked**: Only additions and modifications captured, not deletions from base image.
3. **Large rootfs diffs slow**: Installing large packages (e.g., CUDA) will result in slow sync times.
4. **No deduplication**: Each snapshot is independent, no sharing of common data across snapshots.
5. **Pod eviction = data loss**: No automatic S3 backup while running. Evicted pods lose uncommitted changes.
6. **Single-user only**: No concurrent access protection or locking.
7. **No security isolation**: Containers run privileged, no network policies enforced.

## 6. Future Work

Potential enhancements after MVP validation:

### Robustness Improvements
- **OverlayFS on PVC**: More reliable rootfs preservation using kernel overlay filesystem
- **Periodic S3 backup**: Automatic snapshots every N minutes while running
- **CRIU checkpoint/restore**: Full process state preservation (K8s 1.30+ alpha feature)
- **Incremental sync**: Rsync-style delta uploads to reduce sync time

### Production Readiness
- **agent-sandbox CRD**: Migrate to kubernetes-sigs/agent-sandbox controller for production
- **Warm pool**: Pre-created pods ready for instant assignment (Gitpod pattern)
- **Security hardening**: gVisor or Kata Containers for isolation, network policies, seccomp profiles
- **Multi-tenancy**: Namespace isolation, resource quotas, authentication

### Developer Experience
- **Interactive terminal**: Full PTY support for shell sessions
- **Hot reload**: File watching with automatic sync to S3
- **Snapshot management**: Named snapshots, rollback capability
- **Metrics and monitoring**: Prometheus metrics for sync times, storage usage

### Alternative Storage
- **Custom image per user**: Build container images post-stop for faster restore
- **Registry integration**: Push/pull from ECR or Harbor
- **NFS or CephFS**: Shared filesystem for workspace files

## 7. Cost Analysis (100 Users)

Assumptions:
- 100 active users
- 5GB storage per sandbox
- 50% utilization (50 running, 50 stopped at any time)

| Component | Calculation | Idle/Month | Active/Month |
|-----------|-------------|-----------|-------------|
| PVC (EBS gp3) | 100 users × 5GB × $0.08/GB | $40 | $40 |
| S3 Standard | 100 users × 5GB × $0.023/GB | $11.50 | $11.50 |
| S3 Requests (PUT) | 100 stops/day × 30 days × 1000 files × $0.005/1000 | $0.15 | $0.15 |
| S3 Requests (GET) | 100 starts/day × 30 days × 1000 files × $0.0004/1000 | $0.12 | $0.12 |
| **Total storage** | | **$51.77** | **$51.77 + compute** |

Compute costs (EKS nodes) depend on instance types and scaling strategy. With T3 instances and cluster autoscaling, estimate ~$100-200/month for 50 concurrent pods.

**Total estimated cost for 100 users**: $150-250/month (storage + compute)
**Per-user cost**: $1.50-2.50/month

S3 dominates idle costs. EmptyDir + S3 alternative would eliminate EBS costs but increase S3 GET traffic and slow cold starts.