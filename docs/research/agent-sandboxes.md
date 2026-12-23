# Research: Agent Substrate and Lightweight Linux Sandboxes for Folder-Mounted Agents

**Issue**: [Research Agent Substrate and lightweight Linux sandboxes for folder-mounted agents](https://github.com/WatsonMLDev/finance-discord-bot/issues/7)  
**Status**: Resolved  

---

## Executive Summary

Executing a folder-driven Python agent that inspects financial activity—issuing an **Inquiry** on an ambiguous **Pending Hold** or **Posted Transaction**, recording a user's **Annotation** or **Flag**, reconciling an **Internal Transfer** across **Linked Accounts**, and persisting a learned **Recognition Pattern** into a workspace folder—requires strict isolation between:

1. **Untrusted / prompt-injectable agent execution** (shell tools, Python script evaluation, file edits).
2. **Immutable harness code** (the public Python runtime and agent loop).
3. **Scoped mutable workspace state** (the user's private vault directory).
4. **Authoritative relational state in PostgreSQL** (**Linked Account**, **Pending Hold**, **Posted Transaction**, **Internal Transfer**, **Annotation**, **Inquiry**, **Flag**, and **Recognition Pattern** tables), where raw database credentials and arbitrary SQL must never be exposed inside the sandbox.

Against primary sources:

- **Google's Agent Substrate (`agent-substrate/substrate` v1.0)** is an enterprise Kubernetes actor runtime engineered to multiplex millions of mostly-idle sandboxes (`gVisor` or `Kata` + `Cloud Hypervisor` microVMs) onto smaller warm **WorkerPools** (`10x–30x` oversubscription) with `<500ms` memory-snapshot resumption and zero ambient credentials via an L7 MITM egress gateway (`atenet-egress`). However, it **mandates Kubernetes**, 8+ control/data-plane services, a dedicated **PostgreSQL** actor registry, and **S3/GCS** snapshot storage—far exceeding the operational budget of a single Linux VM.
- **On a single Linux VM already running Docker and PostgreSQL**, **Docker with the `gVisor` (`runsc`) OCI runtime** delivers the **exact same user-space application kernel (`Sentry`) isolation boundary** as Agent Substrate's default sandbox class, requires **no `/dev/kvm`** (via `runsc`'s default `systrap` platform), supports native read-only (`:ro`) harness and read-write (`:rw`) vault bind mounts, and blocks all ambient network egress (`--network=none`) while permitting mediated Postgres tool calls over a bind-mounted Unix domain socket (or isolated internal bridge).
- **For ultra-minimal idle memory on a single VM**, **Bubblewrap (`bwrap`)** provides sub-15ms per-turn unprivileged namespace + seccomp sandboxing with `--ro-bind`, `--bind`, and `--unshare-net`, trading away `gVisor`'s user-space kernel boundary unless nested or upgraded later.
- Designing the agent around **three clean seams**—(1) read-only harness mount, (2) `/workspace` writable vault directory, and (3) credential-free HTTP-over-UDS / HTTP tool gateway to PostgreSQL—allows a single-VM `Docker + runsc` deployment today to port **1:1 without harness code changes** to an Agent Substrate `ActorTemplate` + `DurableDir` + `atenet-egress` deployment at multi-tenant scale.

---

## 1. Agent Substrate (`agent-substrate/substrate`) Deep Dive

All findings in this section are sourced directly from the upstream `agent-substrate/substrate` v1.0 repository documentation and [`ate.dev`](https://ate.dev).

### 1.1 Control Plane and Data Plane Architecture

Agent Substrate decouples stateful agent instances (**Actors**) from physical Kubernetes compute (**Workers**) using a two-tier resource model: low-frequency infrastructure objects live as Kubernetes CRDs, while high-frequency actor lifecycle and placement state lives in PostgreSQL (`docs/concepts/architecture.md`, `README.md`).

| Component | Binary / Resource | Plane & Role | Primary Source |
| :--- | :--- | :--- | :--- |
| **Control Plane API** | `cmd/ateapi` (`ate-api-server`) | Exposes gRPC lifecycle RPCs (`CreateActor`, `ResumeActor`, `SuspendActor`, `RevertActor`, `DeleteActor`), runs the worker scheduler and workflow engine, authenticates via mTLS/OIDC, and authorizes per **Atespace** via an embedded OpenFGA model. | `README.md`; `docs/concepts/architecture.md` |
| **State Store** | PostgreSQL | Stores dynamic `Actor`, `Worker`, `ActorAssignment`, and `ActorTemplate` records for low-latency atomic scheduling outside `etcd` / `kube-apiserver`. Separates DDL schema migration roles from DML runtime query roles. | `docs/concepts/architecture.md`; `docs/guides/operator-install.md` |
| **Pool Controller** | `cmd/atecontroller` | Kubernetes controller reconciling `WorkerPool` CRDs into standby Kubernetes `Deployment`s and `NetworkPolicy` objects, plus syncing worker pod state. | `README.md`; `docs/concepts/architecture.md` |
| **Node Supervisor** | `cmd/atelet` | Node-level `DaemonSet` managing local worker pods, maintaining a content-addressed hard-linked **Sandbox Asset Cache**, and coordinating local/remote snapshot transfers. | `README.md`; `docs/concepts/architecture.md` |
| **Interior Worker Helper** | `cmd/ateworker-gvisor`, `cmd/ateworker-microvm` | Runs *inside* each standby worker pod; exposes gRPC (`RunWorkload`, `CheckpointWorkload`, `RestoreWorkload`) to `atelet` and hosts the `atunnel` listener on port `8443`. | `README.md`; `docs/concepts/architecture.md` |
| **Storage Mover Sidecar** | `cmd/objectstore-plugin` | Sidecar speaking `objectstore.v1` gRPC over a pod Unix socket (`NodeProvider` on `atelet`, `ControlProvider` on `ate-api-server`) to upload/fetch snapshots in **GCS** or **S3** (`ATE_STORAGE_BACKEND`), isolating storage credentials from `atelet`. | `docs/concepts/architecture.md` |
| **Ingress Router** | `cmd/atenet` (`atenet-router`) | Envoy proxy with an external processor (`ext_proc`) that reads the `ate-target-actor: <atespace>/<actor>` header, calls `ResumeActor` on `ate-api-server`, and opens an mTLS `CONNECT` tunnel to the assigned worker's `atunnel:8443`. | `docs/concepts/architecture.md` |
| **Egress PEP Gateway** | `cmd/atenet` (`atenet-egress`) | Default-deny outbound Policy Enforcement Point. Terminates/inspects actor outbound traffic tunneled from `atunnel`, enforces `EgressPolicy` destination rules, and injects upstream API credentials/headers *outside* the sandbox via MITM TLS interception. | `README.md`; `docs/concepts/architecture.md`; `docs/guides/egress-traffic.md` |
| **Identity & Certs** | `cmd/ate-idp-server`, `cmd/podcertcontroller` | Issues short-lived per-actor SPIFFE X.509 certificates and serves OIDC discovery/JWKS so `atenet-egress` can mint per-actor federated JWTs on demand. | `README.md` |

### 1.2 Kubernetes, Sandbox Class, and Host Prerequisites

1. **Mandatory Sandboxing (No Plain Containers)**: Every actor must execute inside either a **gVisor** (`runsc`) sandbox or a **Kata Containers + Cloud Hypervisor** microVM. Plain `runc` Linux containers are explicitly unsupported (`README.md`, *Security Model*).
2. **Kubernetes Cluster Requirements**: Supports the latest stable Kubernetes minor release and `N-1` (`README.md`). Requires cluster-level permissions (`ClusterRoleBindings` for `SandboxConfigs`, `ClusterTrustBundles`, `Nodes`, and MITM signer attestation even when workload watches are scoped with `--watch-namespace`; `docs/concepts/architecture.md`).
3. **Runtime & Kernel Requirements**:
   - **`gvisor` class (`ateworker-gvisor`, default)**: Requires a `runsc` build supporting `--allow-connected-on-save` so active network state survives checkpointing (`docs/concepts/architecture.md`). Does not require hardware virtualization when running gVisor's user-space platform.
   - **`microvm` class (`ateworker-microvm`)**: Runs a Kata Containers guest on Cloud Hypervisor (`cloudhypervisor.org`), requiring `/dev/kvm` hardware virtualization (or nested virtualization) on worker nodes (`README.md`, `docs/concepts/architecture.md`).
   - **Host Tuning & Node Isolation**: Linux hosts running `>1,000` sandboxes must raise kernel ARP/neighbor table thresholds (`net.ipv4.neigh.default.gc_thresh1/2/3 = 4096/16384/32768`; `README.md`). Production installs can isolate control-plane pods (`ate.dev/workloadType=ate-system-infra`) and PostgreSQL (`ate.dev/workloadType=ate-postgres`) onto dedicated tainted nodes via `--cordon-system-infra-components` (`docs/concepts/architecture.md`).

### 1.3 `/workspace` (`DurableDir`), Snapshot Fidelities, Hibernation, and Resume

Agent Substrate captures up to three cumulative layers of state on `SuspendActor`, configured via `snapshotConfig.preferredFidelity` on the `ActorTemplate` (`docs/concepts/architecture.md`):

1. **`VOLUMES`**: Persists only `DurableDir` volumes (such as `/workspace`) mounted into the actor's containers. Survives `ActorTemplate` upgrades (`actorTemplateUid` changes), cold-booting the new container image with `/workspace` intact.
2. **`ROOTFS`**: `VOLUMES` plus mutations written to each container's writable rootfs overlay since boot.
3. **`MEMORY` (default)**: `ROOTFS` plus the running process tree and working RAM. Tied to both `actorTemplateUid` and the exact `sandboxRuntime` version; if no worker offers that runtime version during `ResumeActor`, Substrate gracefully falls back to `ROOTFS` and cold-boots (`docs/concepts/architecture.md`).

**How `/workspace` and RAM Snapshots Work Under the Hood** (`docs/concepts/architecture.md`):
- **Under `ateworker-gvisor`**: `SuspendActor` freezes the process tree via `runsc` checkpointing, splitting `DurableDir` volumes (`fs/`) and rootfs upper layers (`rootfs/`) into separate filesystem checkpoint bundles (`runsc fscheckpoint` when saving `VOLUMES`/`ROOTFS` without RAM).
- **Under `ateworker-microvm`**: Container rootfs overlays (read-only OCI image lower + per-actor writable upper) and `DurableDir` subdirectories are assembled on the host and shared into the guest over a **single `virtio-fs` share** (consuming reclaimable host page cache rather than pinned guest RAM). `SuspendActor` archives the upper/`DurableDir` directories as tarballs alongside a VM memory snapshot, which `ResumeActor` restores via **`userfaultfd` on-demand memory paging**.
- **Golden Snapshots & Latency**: Creating an `ActorTemplate` pre-generates a Version 0 **Golden Snapshot**. `CreateActor` registers the actor in `SUSPENDED` pointing at Version 0. Inbound requests trigger `ResumeActor` in **under 500ms** (with a North Star p95 target of `100ms` and `>500` activations/sec; `README.md`, `docs/concepts/architecture.md`).
- **Async vs. Sync Durability Risk**: By default, `SuspendActor` is **asynchronous**—it returns immediately once `atelet` writes the node-local checkpoint (`locality`), uploading to S3/GCS in the background (`--snapshot-upload-delay`) and keeping local files for fast same-node resume until `--snapshot-detach-delay`. If the Kubernetes node dies before the background upload finishes, the actor enters `CRASHED` (`node holding the actor's latest snapshot no longer exists`), losing that turn's state unless `DURABILITY_MODE_SYNCHRONOUS` (`--mode=sync`) was used (`docs/concepts/architecture.md`, `.agents/skills/actor-lifecycle-triage/references/states.md`).

### 1.4 Actor Concurrency, Request Parking, and `claude-code-multiplex`

- **Actor-to-Worker Mapping & Concurrency**: Each `Actor` is a single stateful instance (`0..1` active `ActorAssignment` at a time; concurrent HTTP requests to the *same* `ate-target-actor` tunnel through `atunnel` to that running actor sandbox). Meanwhile, a single `Worker` pod can host **multiple concurrent `ActorAssignment`s** (`Worker "1" *-- "*" ActorAssignment` in `docs/concepts/architecture.md`), each isolated inside its own `runsc` or microVM sandbox and private `veth` interface, up to the worker pod's CPU and memory limits (`.agents/skills/actor-lifecycle-triage/references/states.md`).
- **Request Parking During Pool Saturation**: When all warm workers in a `WorkerPool` are occupied and a wakeup arrives for a `SUSPENDED` actor, `ate-api-server` returns `ResourceExhausted` (or transient `FailedPrecondition` / `Unavailable`). Rather than failing immediately with HTTP `503`, `atenet-router`'s `ext_proc` **parks** the inbound HTTP request up to `--parked-request-budget` (default `5s`, bounded by `--parked-request-max`) and retries resumption with exponential backoff until another actor suspends and frees a worker (`README.md`, `docs/concepts/request-parking.md`).
- **How `claude-code-multiplex` Operates** (`demos/claude-code-multiplex/README.md`):
  - Registers three stateful Claude Code actors (`luna`, `mars`, `orion`) across a 2-pod `WorkerPool` in namespace/atespace `claude-multiplex-demo`, building a `node:20-slim` + Claude Code OCI image pinned by `sha256` digest.
  - Rather than routing HTTP traffic through `atenet-router` (`ate-target-actor`), the Go dashboard (`demos/claude-code-multiplex/ui/server.go`) calls `ateapi` gRPC (`ResumeActor` / `SuspendActor`) directly: when all 2 pods are busy, a task for the 3rd agent waits `queued` in the dashboard until a running task finishes and its actor suspends—checkpointing working memory and filesystem state (`DurableDir` / overlay) to `SNAPSHOT_LOCATION` and freeing the pod.
  - Configures per-actor `EgressPolicy` rules allowing TLS egress solely to `api.anthropic.com:443` (everything else is default-denied by `atenet-egress`). Notably, the demo documents active runtime workarounds for `atelet` OCI bundle handling of `Args`, `Secret`, and symlinks (`#189`, `#197`; `demos/claude-code-multiplex/README.md`).

### 1.5 Operational Weight & Egress Protocol Constraints (PostgreSQL Impact)

For a single-VM deployment, Agent Substrate imposes heavy structural friction:
1. **Infrastructure Sprawl**: Requires running Kubernetes (`kind`/k3s/GKE), `ate-api-server`, `atecontroller`, `atelet`, `atenet-router`, `atenet-egress`, `ate-idp-server`, `podcertcontroller`, `objectstore-plugin`, a control-plane PostgreSQL database, an S3/GCS bucket (e.g., MinIO/rustfs locally), and an OCI image registry for digest-pinned templates (`README.md`, `demos/claude-code-multiplex/README.md`).
2. **No Dynamic Local Host Bind Mounts**: Actors are instantiated from immutable digest-pinned `ActorTemplate` Golden Snapshots + `DurableDir` snapshot tarballs/bundles (`docs/concepts/architecture.md`), not ad-hoc host directory bind mounts on a VM filesystem.
3. **Raw PostgreSQL TCP Egress Blocked by Default**: `atenet-router` and `atenet-egress` are architected around HTTP(S)/gRPC L7 mediation (`docs/concepts/architecture.md` notes non-HTTP raw TCP on non-default ports is unsupported on ingress tunnels, and `docs/guides/egress-traffic.md` restricts outbound actor traffic through the `atenet-egress` PEP). An actor cannot—and under Substrate's zero-credential model *should not*—open raw PostgreSQL wire-protocol connections (`:5432`) with ambient DB credentials; database operations must flow through an HTTP/gRPC tool service where `atenet-egress` can inject/verify identity.

---

## 2. Single-VM Docker-Compatible Sandbox Alternatives

Our target baseline is an **existing single Linux VM** already running Docker Engine and PostgreSQL for `finance-discord-bot`. Below is the primary-source evaluation of four lighter sandboxing options.

### 2.1 Docker with `gVisor` (`runsc` OCI Runtime)

- **Mechanism**: Installs `runsc` as an OCI runtime in `/etc/docker/daemon.json` (`sudo runsc install && sudo systemctl restart docker`) and launches sandboxes with `docker run --runtime=runsc` ([gVisor Docker Quickstart](https://gvisor.dev/docs/user_guide/quick_start/docker/)).
- **Security Boundary**: Implements a memory-safe Go application kernel (**Sentry**) that intercepts guest application syscalls in user space, paired with an external filesystem proxy (**Gofer**) and **Directfs** ([gVisor Architecture Guide](https://gvisor.dev/docs/architecture_guide/overview/)). Crucially, `runsc`'s default **`systrap`** platform uses `seccomp-bpf` + trap interception completely in user space—meaning **it does not require `/dev/kvm`** and runs reliably on standard cloud VMs without nested virtualization ([gVisor Platforms — Systrap](https://gvisor.dev/docs/architecture_guide/platforms/)). Can also be combined with Rootless Docker ([gVisor Rootless](https://gvisor.dev/docs/user_guide/rootless/)).
- **Filesystem Mounts (`:ro` Harness + `:rw` Vault)**:
  - Container `rootfs` accesses image layers via `Directfs` without extra proxy hops ([gVisor Filesystem](https://gvisor.dev/docs/user_guide/filesystem/)).
  - Host bind mounts (`-v /host/harness:/app/harness:ro` and `-v /host/vaults/user1:/workspace:rw`) default to `--file-access-mounts=shared`, where `runsc` revalidates dentry caches on access so concurrent host edits (e.g., human editing vault Markdown or git pull on the harness) stay coherent. If a vault directory is exclusively mutated inside the sandbox while active, `--file-access-mounts=exclusive` enables aggressive caching ([gVisor Filesystem Config](https://gvisor.dev/docs/user_guide/filesystem/)).
- **Network & Mediated Postgres Access**: Running `--network=none` completely removes external network interfaces inside the `Sentry` ([Docker Networking — None](https://docs.docker.com/engine/network/drivers/none/)). A host-side tool proxy listening on a bind-mounted Unix domain socket (`-v /run/finance-tools/user1.sock:/run/tools.sock`)—or a dedicated `--internal` Docker bridge reaching only the host tool gateway—lets the sandboxed Python agent invoke typed LLM/Postgres tools without holding DB credentials or arbitrary internet access.
- **Latency Model**: Cold `docker run --runtime=runsc` + Python startup takes `~350–700ms`. Keeping a **warm per-active-user container** (or `docker exec` into a warm container that enters the turn context, with idle TTL teardown after e.g. 10–15 minutes) drops interactive Discord turn dispatch to **`~15–50ms`**—matching or beating Agent Substrate's `<500ms` snapshot restore without needing S3/GCS or Kubernetes. (`runsc checkpoint` / `runsc restore` is also available directly if memory checkpointing is ever desired; [gVisor Checkpoint/Restore](https://gvisor.dev/docs/user_guide/checkpoint_restore/).)

### 2.2 Rootless Docker / Rootless Podman + Read-Only Bind Mounts / OverlayFS

- **Mechanism**: Runs the container engine and OCI runtime (`runc`/`crun`) entirely inside an unprivileged user namespace (`RootlessKit` in [Rootless Docker](https://docs.docker.com/engine/security/rootless/); daemonless fork/exec in [Rootless Podman](https://docs.podman.io/en/latest/markdown/podman.1.html)). Container `UID 0` maps to an unprivileged host UID/subUID.
- **Filesystem Mounts**:
  - Supports `-v /host/harness:/app/harness:ro` and `-v /host/vault:/workspace:rw` (subject to user-namespace UID mapping via `--userns=keep-id` in Podman so vault files remain owned by the bot's host user; [Podman `run` mounts](https://docs.podman.io/en/latest/markdown/podman-run.1.html)).
  - Podman additionally supports **overlay volume mounts (`-v /host/dir:/container/dir:O`)**, mounting a host directory as a read-only OverlayFS lower layer with an ephemeral container-scoped upper layer that vanishes on exit—handy for scratch dependency caches or dry-run workspace previews ([Podman Overlay Mounts](https://docs.podman.io/en/latest/markdown/podman-run.1.html)).
- **Network Isolation**: Supports `--network=none` (zero network stack) or unprivileged user-mode networking via `pasta` / `slirp4netns` ([Podman Networking](https://docs.podman.io/en/latest/markdown/podman-run.1.html), [Docker Rootless Networking](https://docs.docker.com/engine/security/rootless/)).
- **Trade-off**: Faster I/O than `gVisor` on metadata-heavy bind mounts and `~150–350ms` cold start (`~10–30ms` warm `exec`), **but shares the host Linux kernel syscall interface**. Kernel vulnerability exposure relies on Linux namespaces, capability dropping (`--cap-drop=ALL`), `--security-opt=no-new-privileges`, and default `seccomp` profiles rather than a distinct user-space kernel.

### 2.3 Bubblewrap (`bwrap`) Per-Turn Namespace Sandboxes

- **Mechanism**: Single unprivileged C binary ([`containers/bubblewrap`](https://github.com/containers/bubblewrap), built for Flatpak) that constructs an empty `tmpfs` root and selectively bind-mounts paths inside new Linux `user`, `mount`, `pid`, `net`, `ipc`, `uts`, and `cgroup` namespaces (`--unshare-all`), optionally loading a compiled BPF filter (`--seccomp FD`) and reaping children automatically (`--die-with-parent`).
- **Filesystem & Socket Layout**:
  ```bash
  bwrap \
    --unshare-all \
    --die-with-parent \
    --ro-bind /usr /usr \
    --ro-bind /lib /lib --ro-bind-try /lib64 /lib64 \
    --ro-bind /opt/finance-bot/venv /opt/venv \
    --ro-bind /opt/finance-bot/harness /app/harness \
    --bind /var/lib/finance-bot/vaults/user_123 /workspace \
    --ro-bind /run/finance-bot/tool-sockets/user_123.sock /run/tools.sock \
    --proc /proc --dev /dev --tmpfs /tmp \
    --chdir /workspace \
    /opt/venv/bin/python /app/harness/run_turn.py
  ```
- **Trade-off**:
  - **Pros**: Near-zero startup overhead (**`~5–15ms` cold spawn** per Discord message plus Python interpreter import time `~30–80ms`), zero idle RAM when no turn is executing, zero Docker image rebuild loop during development, and `--unshare-net` completely severs TCP/IP while still allowing RPC over the bind-mounted Unix domain socket (`/run/tools.sock`).
  - **Cons**: Shares the host Linux kernel (like `runc`), requires manually curating host `/usr`/`venv` paths and a custom `seccomp` profile if tightening beyond namespaces, and **does not enforce memory/CPU limits by itself** (must be wrapped in `systemd-run --user --scope -p MemoryMax=512M -p CPUQuota=100% bwrap ...` to prevent OOM/fork-bomb DoS on the host VM).

### 2.4 Self-Hosted Agent Sandbox Managers (`OpenSandbox`, `Daytona`, `Firecracker`)

| Platform | Architecture & Primary Source | Fit for Single-VM Folder-Mounted Finance Agent |
| :--- | :--- | :--- |
| **OpenSandbox** ([`opensandbox-group/OpenSandbox`](https://github.com/opensandbox-group/OpenSandbox), [`open-sandbox.ai`](https://open-sandbox.ai)) | Python/TS/Go Lifecycle & Execution SDK talking to `opensandbox-server`, which spawns sandboxes on **local Docker** (`runc`, `gVisor` `runsc`, or Kata) or **Kubernetes**, injecting a lightweight Go runner (`opensandbox/execd`) inside each sandbox for command/file execution and egress control. | **Strong optional wrapper over Docker + `runsc`**: Supports explicit allowlisted host directory bind mounts (`storage.allowed_host_paths` in `.sandbox.toml`, with `ro`/`rw` and subpaths) and provides a dual Docker-to-Kubernetes runtime API. Adds `opensandbox-server` + `execd` process overhead compared to direct Docker SDK / CLI calls. |
| **Daytona** ([`daytonaio/daytona`](https://github.com/daytonaio/daytona), [`daytona.io/docs`](https://www.daytona.io/docs/)) | Self-hosted Docker Compose control plane (`daytona-api`, `daytona-proxy`, runner mounting `/var/run/docker.sock` / DinD) achieving **`<90ms`** sandbox creation from pre-baked environment snapshots. | **Poor fit for host-folder vaults**: Abstracts persistence through Daytona `Volumes` (FUSE / S3-backed mounts) rather than lightweight per-user host directory bind trees (`ro` harness + `rw` vault), and adds multi-container API/proxy/DinD operational weight onto a single VM. |
| **Firecracker MicroVMs** ([`firecracker-microvm/firecracker`](https://github.com/firecracker-microvm/firecracker)) | Minimalist Rust KVM VMM booting Linux guests in **`<125ms`** with **`<5 MiB`** VMM memory overhead per microVM. | **Poor fit for folder-mounted single-VM setups**: (1) Strictly requires `/dev/kvm` (unavailable on non-nested cloud VMs); (2) **Intentionally omits `virtio-fs`** host directory sharing (`virtio-block` ext4 images only; see `firecracker#1180`), preventing live shared host folder vaults without custom block-image sync or NFS/vsock bridges. (This is why Agent Substrate chose **Cloud Hypervisor** over Firecracker for `ateworker-microvm`.) |

---

## 3. Filesystem Mounts, Latency & Concurrency Comparison Matrix

The matrix below compares all evaluated runtimes against the concrete requirements of `finance-discord-bot`: interactive Discord chat latency, a **read-only public Python harness**, a **writable private vault folder** (storing user **Recognition Pattern** files, **Annotation** context, etc.), and **mediated PostgreSQL tool access** (protecting **Linked Account**, **Pending Hold**, **Posted Transaction**, **Internal Transfer**, **Annotation**, **Inquiry**, **Flag**, and **Recognition Pattern** records).

| Dimension | Agent Substrate (`ate` v1.0) | Docker + `gVisor` (`runsc`) | Rootless Podman / Docker (`crun`/`runc`) | Bubblewrap (`bwrap` + `systemd-run`) | OpenSandbox (Docker + `runsc` mode) | Firecracker MicroVM Wrappers |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Kernel / Isolation Boundary** | `gVisor` user-space kernel (`Sentry`) **or** Kata + Cloud Hypervisor KVM guest | `gVisor` user-space kernel (`Sentry` + `Directfs`/`Gofer`) | Shared host Linux kernel (userns + seccomp + capabilities) | Shared host Linux kernel (userns + mount/pid/net ns + seccomp) | `gVisor` (`runsc`) when configured on host Docker daemon | Dedicated guest Linux kernel via KVM (`/dev/kvm`) |
| **Host Prerequisites** | K8s cluster, 8+ services, Postgres, S3/GCS, OCI registry (`KVM` only for `microvm`) | Existing Docker daemon + `runsc` binary (**no `/dev/kvm` needed** via `systrap`) | Unprivileged `subuid`/`subgid` + Podman or Rootless Docker (**no `/dev/kvm`**) | `bwrap` binary + unprivileged userns (**no daemon, no `/dev/kvm`**) | Docker + `runsc` + `opensandbox-server` container | **`/dev/kvm` mandatory** (bare-metal or nested virt VM) |
| **Cold Start Latency** | `~200–500ms` (from Golden Snapshot); seconds on template build | `~350–700ms` (`docker run --runtime=runsc` + Python boot) | `~150–350ms` (`podman/docker run` + Python boot) | **`~5–15ms` sandbox** (`~40–95ms` total incl. Python start) | `~400–800ms` (container start + `execd` init) | `<125ms` guest kernel boot (`~200–400ms` incl. rootfs/Python) |
| **Warm Interactive Turn Latency** | **`<100–500ms`** (`ResumeActor` from node-local or S3/GCS snapshot; `~5ms` if already `RUNNING`) | **`~15–50ms`** (`docker exec` or UDS request into warm container) | **`~10–30ms`** (`podman/docker exec` into warm container) | N/A (stateless per-turn process; `~40–95ms` every turn, or warm daemon) | **`~15–40ms`** (HTTP/gRPC call to warm `execd`) | **`~10–30ms`** (`vsock` RPC into warm microVM, or `<50ms` snapshot restore) |
| **Read-Only Public Python Harness** | Baked into digest-pinned `ActorTemplate` OCI image (immutable lower layer) | Native `-v /host/harness:/app/harness:ro` (or baked into image) | Native `-v /host/harness:/app/harness:ro` (plus `:O` overlay option) | Native `--ro-bind /host/harness /app/harness` (zero image build) | Allowlisted host volume mount (`read_only=true` in Lifecycle API) | Requires baking into ext4 `virtio-block` image (no native `virtio-fs`) |
| **Writable Private Vault Folder** | `DurableDir` mounted at `/workspace` (persisted via snapshot bundles/tars to S3/GCS) | Native `-v /host/vaults/<user>:/workspace:rw` (`shared` dentry mode) | Native `-v /host/vaults/<user>:/workspace:rw` (`--userns=keep-id`) | Native `--bind /host/vaults/<user> /workspace` | Allowlisted host volume mount (`read_only=false`, subpath per user) | No native `virtio-fs`; requires per-user ext4 loop image or `vsock` NFS/9p shim |
| **Controlled Postgres Tool Access** | `atenet-egress` default-deny PEP; blocks raw `:5432` TCP, injects JWT/creds on L7 HTTP/gRPC gateway | `--network=none` + bind-mounted host Unix socket (`-v .../tool.sock:/run/tools.sock`) or `--internal` bridge | `--network=none` + bind-mounted host Unix socket (zero raw TCP/Postgres access) | `--unshare-net` + `--ro-bind` host Unix socket (zero IP stack inside sandbox) | Per-sandbox egress policy + internal HTTP gateway | `virtio-vsock` proxy to host tool daemon (no guest NIC needed) |
| **Concurrency & Idle Multiplexing** | `10x–30x` oversubscription via RAM/FS snapshot-to-S3 + `atenet-router` Request Parking (`5s`) | Warm active container per chatting user + idle TTL stop (e.g., 10m); vault persists on host disk | Warm active container + idle TTL stop, or ephemeral per-turn container | Ephemeral per-turn process (`0 MiB` idle RAM; OS page cache only) | Pool/auto-pause managed by `opensandbox-server` | Ephemeral or paused microVM snapshots on local NVMe |
| **Single-VM Operational Weight** | **Very High** (K8s + CRDs + 8 daemons + Postgres + S3/GCS + MITM PKI) | **Very Low** (1 `runsc` binary + 3 lines in `/etc/docker/daemon.json`) | **Low** (standard Podman/Rootless Docker; UID mapping care needed) | **Minimal** (single `apt`/`pacman` package; needs `systemd-run` for cgroups) | **Low–Medium** (1 extra control-plane server container + `execd` image) | **High** (custom rootfs builder, KVM device/jailer management, vsock bridges) |

---

## 4. Recommended Single-VM Pattern & Zero-Rewrite Promotion Path to Agent Substrate

### 4.1 Single-VM Recommended Architecture: Docker + `gVisor` (`runsc`) with Ephemeral Warm TTL

On a single Linux VM already running Docker and PostgreSQL, **Docker with `gVisor` (`runsc`)** captures Agent Substrate's primary security guarantee (a memory-safe user-space kernel isolating untrusted agent tool/code execution from the host Linux kernel) at **<1% of the operational complexity**:

```mermaid
flowchart LR
    Discord["Discord Bot Gateway\n(Host Process / Container)"]
    ToolAPI["Mediated Finance Tool Service\n(Host Process, Per-User Scoped Socket)"]
    PG[("PostgreSQL\nLinked Accounts, Pending Holds,\nPosted Transactions, Internal Transfers,\nAnnotations, Inquiries, Flags,\nRecognition Patterns")]

    subgraph Sandbox["Docker Container (--runtime=runsc --network=none)"]
        Agent["Python Agent Runner"]
        Harness["/app/harness (:ro)\nPublic Python Harness"]
        Vault["/workspace (:rw)\nPrivate User Vault Folder"]
        Sock["/run/tools.sock\n(Bind-Mounted Unix Socket)"]
    end

    Discord -->|"Turn Dispatch (exec / UDS)"| Agent
    Agent -->|"Reads"| Harness
    Agent -->|"Reads / Writes"| Vault
    Agent -->|"Typed HTTP-over-UDS RPCs\n(Zero DB / LLM Secrets)"| Sock
    Sock --> ToolAPI
    ToolAPI -->|"Parameterized SQL +\nTenant & Invariant Checks"| PG
```

1. **Zero Credentials in the Sandbox**: Set `--network=none` (and `--cap-drop=ALL --security-opt=no-new-privileges --pids-limit=256 --memory=512m --cpus=1.0`). Neither `DATABASE_URL` nor LLM API keys enter the container environment.
2. **Two-Mount Filesystem Contract**:
   - `/app/harness` mounted `:ro` (public Python agent harness and read-only skills).
   - `/workspace` mounted `:rw` to the user's private vault directory on the host VM (holding human-auditable Markdown notes, exported **Recognition Pattern** summaries, and scratch analysis scripts). Keep `runsc`'s default `--file-access-mounts=shared` so host-side vault inspection or git synchronization stays cache-coherent.
3. **Mediated Postgres & LLM Tool Socket**: Mount a per-user Unix domain socket (`/run/tools.sock`) into the container. The Python harness makes standard HTTP-over-UDS requests (e.g., via `httpx.AsyncHTTPTransport(uds="/run/tools.sock")`) to a host-side tool service that:
   - Proxies approved LLM completions (injecting the real API key outside the sandbox, mirroring `atenet-egress`).
   - Exposes narrow, domain-validated operations over PostgreSQL—such as listing unexplained **Pending Hold** or **Posted Transaction** items for an **Inquiry**, recording a user's **Annotation** or **Flag**, linking an **Internal Transfer** across **Linked Accounts**, or upserting a **Recognition Pattern**—so a prompt-injected script inside `/workspace` can never execute `DROP TABLE`, bypass tenant scoping, or exfiltrate raw **Linked Account** tokens.
4. **Interactive Discord Latency via Warm Idle-TTL Containers**: Keep a user's `runsc` container warm during an active Discord clarification thread (`~15–50ms` turn latency) and stop/remove it after 10–15 minutes of inactivity. Because durable state lives in `/workspace` (bind mount) and PostgreSQL (via the tool socket), stopping an idle container frees 100% of its RAM without needing memory checkpoint uploads to S3.
   - *Lightweight Fallback*: If dozens of users chat concurrently on a RAM-constrained `<2–4 GiB` VM, the exact same `/app/harness` (`--ro-bind`), `/workspace` (`--bind`), and `/run/tools.sock` (`--ro-bind`) contract can run per-turn under `systemd-run --scope ... bwrap --unshare-all` with zero idle memory, upgrading to `--runtime=runsc` simply by switching the launcher driver.

### 4.2 Direct 1:1 Translation to Enterprise Multi-Instance Deployments (Agent Substrate)

Because the single-VM design enforces the same architectural boundaries as Agent Substrate, migrating to `agent-substrate/substrate` on Kubernetes later requires **zero changes to the Python agent harness or domain logic**:

| Single-VM Seam (`Docker + runsc`) | Agent Substrate Enterprise Equivalent (`ate` v1.0) | Why It Ports Cleanly |
| :--- | :--- | :--- |
| `--runtime=runsc` container image + `:ro` `/app/harness` | `ActorTemplate` digest-pinned OCI image on a `gvisor` `WorkerPool` | Identical `gVisor` `Sentry` syscall semantics; baking `/app/harness` into the OCI image generates a shared Version 0 Golden Snapshot (`docs/concepts/architecture.md`). |
| `:rw` host bind mount at `/workspace` | `DurableDir` volume mounted at `/workspace` (`VOLUMES` or `MEMORY` fidelity) | The agent still reads and writes `/workspace` with standard POSIX file I/O; `atelet` + `objectstore-plugin` transparently snapshot `/workspace` to S3/GCS across worker migrations (`docs/concepts/architecture.md`). |
| HTTP-over-UDS requests to `/run/tools.sock` (zero secrets in env) | HTTP(S) requests routed through `atunnel` to `atenet-egress` PEP | Switching the `httpx` client base URL from `http+unix:///run/tools.sock` to `https://finance-tools.internal` lets `atenet-egress` verify/inject per-actor SPIFFE/OIDC JWTs and LLM API keys outside the sandbox (`README.md`, `docs/guides/egress-traffic.md`). |
| Per-user asyncio lock + warm container idle-TTL reaper | `atenet-router` (`ate-target-actor`) + `Request Parking` + `SuspendActor` | Per-actor turn serialization and `WorkerPool` oversubscription move from an in-process Python manager into `ate-api-server` and `atenet-router` (`docs/concepts/request-parking.md`). |

---

## Primary Sources Cited

1. **Agent Substrate Repository Overview & Quickstart (`v1.0`)**: [`github.com/agent-substrate/substrate/blob/main/README.md`](https://github.com/agent-substrate/substrate/blob/main/README.md) and [`ate.dev`](https://ate.dev)
2. **Agent Substrate Architecture (`ateapi`, `atecontroller`, `atelet`, `ateworker`, `atenet`, `DurableDir`, Snapshot Fidelities)**: [`github.com/agent-substrate/substrate/blob/main/docs/concepts/architecture.md`](https://github.com/agent-substrate/substrate/blob/main/docs/concepts/architecture.md)
3. **Agent Substrate Request Parking (`atenet-router`, `--parked-request-budget`)**: [`github.com/agent-substrate/substrate/blob/main/docs/concepts/request-parking.md`](https://github.com/agent-substrate/substrate/blob/main/docs/concepts/request-parking.md)
4. **Agent Substrate Egress Traffic & Credential Injection (`atenet-egress` PEP)**: [`github.com/agent-substrate/substrate/blob/main/docs/guides/egress-traffic.md`](https://github.com/agent-substrate/substrate/blob/main/docs/guides/egress-traffic.md) and [`github.com/agent-substrate/substrate/blob/main/docs/guides/egress-credential-injection.md`](https://github.com/agent-substrate/substrate/blob/main/docs/guides/egress-credential-injection.md)
5. **Agent Substrate Operator Installation (`ate-setup`, PostgreSQL & Storage Config)**: [`github.com/agent-substrate/substrate/blob/main/docs/guides/operator-install.md`](https://github.com/agent-substrate/substrate/blob/main/docs/guides/operator-install.md)
6. **Agent Substrate Claude Code Multiplex Demo**: [`github.com/agent-substrate/substrate/blob/main/demos/claude-code-multiplex/README.md`](https://github.com/agent-substrate/substrate/blob/main/demos/claude-code-multiplex/README.md)
7. **Agent Substrate Actor Lifecycle States & Crash Triage**: [`github.com/agent-substrate/substrate/blob/main/.agents/skills/actor-lifecycle-triage/references/states.md`](https://github.com/agent-substrate/substrate/blob/main/.agents/skills/actor-lifecycle-triage/references/states.md)
8. **gVisor Official Documentation (Docker `runsc` Quickstart, Architecture, `Systrap` Platform, Filesystem `Directfs`/Bind Mounts, Rootless, Checkpoint/Restore)**:
   - [`gvisor.dev/docs/user_guide/quick_start/docker/`](https://gvisor.dev/docs/user_guide/quick_start/docker/)
   - [`gvisor.dev/docs/architecture_guide/overview/`](https://gvisor.dev/docs/architecture_guide/overview/)
   - [`gvisor.dev/docs/architecture_guide/platforms/`](https://gvisor.dev/docs/architecture_guide/platforms/)
   - [`gvisor.dev/docs/user_guide/filesystem/`](https://gvisor.dev/docs/user_guide/filesystem/)
   - [`gvisor.dev/docs/user_guide/rootless/`](https://gvisor.dev/docs/user_guide/rootless/)
   - [`gvisor.dev/docs/user_guide/checkpoint_restore/`](https://gvisor.dev/docs/user_guide/checkpoint_restore/)
9. **Docker Engine Official Documentation (Rootless Mode & `--network=none`)**:
   - [`docs.docker.com/engine/security/rootless/`](https://docs.docker.com/engine/security/rootless/)
   - [`docs.docker.com/engine/network/drivers/none/`](https://docs.docker.com/engine/network/drivers/none/)
10. **Podman Official Documentation (`podman-run` Volume `:ro`, Overlay `:O`, `--userns`, and `pasta`/`slirp4netns` Rootless Networking)**: [`docs.podman.io/en/latest/markdown/podman-run.1.html`](https://docs.podman.io/en/latest/markdown/podman-run.1.html)
11. **Bubblewrap (`bwrap`) Official Repository**: [`github.com/containers/bubblewrap`](https://github.com/containers/bubblewrap)
12. **OpenSandbox Official Repository & Docs (`opensandbox-server`, `execd`, Host Volumes)**: [`github.com/opensandbox-group/OpenSandbox`](https://github.com/opensandbox-group/OpenSandbox) and [`open-sandbox.ai`](https://open-sandbox.ai)
13. **Daytona Official Repository & Docs**: [`github.com/daytonaio/daytona`](https://github.com/daytonaio/daytona) and [`daytona.io/docs`](https://www.daytona.io/docs/)
14. **Firecracker MicroVM Official Repository & Design Specification (`/dev/kvm`, `<125ms` boot, `<5 MiB` overhead, `virtio-block` device model)**: [`github.com/firecracker-microvm/firecracker`](https://github.com/firecracker-microvm/firecracker)
