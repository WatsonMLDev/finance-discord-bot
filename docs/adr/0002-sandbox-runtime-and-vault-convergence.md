---
status: accepted
---

# Sandbox Runtime, Stateless Host Loop, and Vault Convergence Model

Building on the `Method`/`Vault` split and staged per-run workspace assembly in [ADR 0001](./0001-public-method-private-vault-and-postgres-boundary.md), we isolate agent execution, scale the orchestration loop, and converge concurrent `Vault` mutations using four boundaries:

1. **Sandbox runtime (`Docker + gVisor runsc` behind a runtime adapter)**: On the Linux VM, each Discord turn or background reconciliation run executes inside an **ephemeral** Docker container running under `gVisor` (`runsc`), delivering the same `Sentry` user-space kernel boundary as Google's Agent Substrate without Kubernetes, S3 snapshot storage, or `/dev/kvm`. Container lifecycle and mounts sit behind a thin runtime adapter so local dev/CI without `runsc` can fall back to standard Docker (`runc`), and enterprise deployments can swap in Agent Substrate `WorkerPools` (or warm container pools) with zero changes to the agent harness or `Method`.
2. **Stateless host-side LLM loop + `--network=none` sandbox**: The LLM reasoning loop runs in a **stateless** host Python harness with all session and turn state persisted in Postgres, allowing the orchestrator tier to scale horizontally to `N` pods in front of a sandbox pool at enterprise scale. Each sandbox runs with `--network=none` and zero ambient credentials (no LLM, Plaid, Discord, or Postgres secrets), invoking `method/_tools/*.py` against a bind-mounted **HTTP-over-Unix-Domain-Socket** host helper (matching an HTTP/gRPC gateway behind `atenet-egress` in Agent Substrate).
3. **Turn/run snapshot isolation for mid-flight updates**: An in-flight Discord turn or background reconciliation run sees a frozen staged snapshot of `Method` and `Vault` until completion, preserving ICM's progressive-loading invariants. Mid-flight changes never hot-swap files under a running agent; instead, the run validates against the current `Vault` revision before committing, and the next Discord turn automatically re-stages from the latest revision.
4. **Serialized commit gate with a three-tier conflict ladder**: Every staged workspace records the `Vault` revision and per-file hashes it was built from. Before committing validated mutations (`check.md` passing), the host acquires a Postgres advisory lock and resolves changes in three tiers:
   - **Tier 1 — Disjoint files (fast path)**: When no touched `Vault` file changed since snapshot (the common case for one-file-per-rule `Recognition Pattern` shelves), atomically write the files to `Vault`, bump the `Vault` revision counter, and optionally create a git commit if the user backs their `Vault` with git.
   - **Tier 2 — Same file, non-contradictory overlap**: When two runs touch the same file with structurally additive, non-contradictory edits, attempt a validated merge that must pass `check.md` and record an audit log entry of what was merged.
   - **Tier 3 — Semantic conflict or validation failure**: Never silently overwrite financial rules. Park the conflicting proposal in Postgres and open a dedicated **HITL conflict-resolution thread in Discord** presenting both diffs so the user decides how to reconcile them.

## Considered Options

- **Running Google Agent Substrate directly on the single Linux VM**: Rejected for the personal host because it mandates Kubernetes, 8+ control/data-plane services, a dedicated actor registry, and S3/GCS snapshot storage; preserved instead as a 1:1 enterprise promotion target via our runtime adapter and HTTP tool contract.
- **Bubblewrap (`bwrap`) or plain Docker (`runc`) as the production runtime**: Rejected as the primary production boundary because both share the host Linux kernel syscall surface (`runc` remains a dev/CI fallback behind the adapter).
- **In-sandbox LLM loop with a local L7 MITM egress proxy**: Rejected because keeping the LLM loop in a stateless host harness eliminates outbound networking (`--network=none`) and credential injection complexity on a single VM while matching modern horizontally scalable orchestrator designs.
- **Warm reusable container pool for v1**: Deferred behind the runtime adapter because ephemeral `runsc` containers (~200–400ms startup) are negligible compared to multi-second LLM turns and guarantee zero cross-turn state leakage.
- **Per-session Git worktrees + 3-way merge or async append-only outbox consolidator**: Rejected as the primary convergence mechanism because worktrees force a Git dependency on every user's `Vault`, while an async consolidator introduces eventual-consistency lag right after a user confirms a `Recognition Pattern` in Discord.
- **Last-write-wins or silent LLM auto-merge on conflicting rules**: Rejected because silent overwrites or unreviewed merges of personal budget or `Recognition Pattern` rules risk misclassifying financial history.

## Consequences

- Even under prompt injection from a malicious merchant string in a Plaid payload, the sandboxed shell has no outbound network and no credentials to exfiltrate.
- Keeping conversation/turn state in Postgres rather than in-memory ensures the host harness is stateless and horizontally scalable when promoted to enterprise multi-instance deployments.
- Concurrent `Recognition Pattern` creation commits immediately with strong consistency, while rare same-file semantic conflicts surface transparently to the user in a dedicated Discord thread.
- The upcoming harness prototype must empirically test staged workspace assembly, `runsc`/`runc` execution over HTTP-over-UDS, mid-flight snapshot isolation, and all three conflict tiers under concurrent runs.

## Empirical Refinements (Prototype #6)

Validated via the throwaway Python harness prototype on branch [`prototype/folder-agent-harness`](https://github.com/WatsonMLDev/finance-discord-bot/tree/prototype/folder-agent-harness) (local subprocess and Docker `runc`, `--network=none`, `--read-only`):

1. **Staged DB write-intents (prevents DB-vs-`Vault` split-brain)**: Ledger mutations (`annotate`, `bulk-reclassify`) executed mid-turn over UDS must be buffered as staged write-intents rather than committed immediately. They execute inside the same Postgres advisory-lock commit step only when the `Vault` commit gate succeeds, so a Tier 3 `Vault` conflict never leaves conflicting bulk-reclassified rows already committed in Postgres.
2. **Cross-file `check.md` validation + single stale-snapshot retry**: `check.md` must always validate the candidate merged against the **live `Vault` tree** inside the commit lock (not only modified files), catching cross-file invariants such as a new pattern referencing a category removed mid-flight. When validation fails solely while `base_rev < live_rev`, the harness should automatically re-stage and retry once before escalating to a Tier 3 Discord conflict thread.
3. **One container per turn + explicit UDS socket permissions**: Spawning a fresh container per tool call incurred ~1.0–2.3s startup overhead per call on `runc`. Scoping the ephemeral container to one per turn (`docker create` + `docker exec` per tool call + `docker rm -f`) preserves turn isolation while cutting per-tool latency. Host UDS sockets bind-mounted into containers require explicit permissions (e.g., `0o666` inside a private per-run directory, or matching container UID/GID) so non-root sandbox processes can connect.
