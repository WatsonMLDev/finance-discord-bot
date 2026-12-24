# THROWAWAY PROTOTYPE — Minimal Python Folder-Agent Harness

> **Status**: Throwaway prototype for [Prototype minimal Python folder-agent harness under concurrent chat and mid-flight updates](https://github.com/WatsonMLDev/finance-discord-bot/issues/6).
> Not production code. Lives only on throwaway branch `prototype/folder-agent-harness`.

## Question Being Answered

Empirically testing [ADR 0001](../docs/adr/0001-public-method-private-vault-and-postgres-boundary.md) and [ADR 0002](../docs/adr/0002-sandbox-runtime-and-vault-convergence.md):
Does our minimal Python folder-agent harness, staged ICM workspace layout, HTTP-over-UDS tool boundary, and three-tier serialized Vault commit gate hold up when concurrent Discord `Inquiry` turns, background reconciliation runs, and mid-flight rule/folder updates collide?

## How to Run

Zero external dependencies (Python 3 stdlib only):

```bash
# Fast local subprocess runtime (zero Docker required)
python3 prototype_harness/run_prototype.py

# Real Docker sandbox runtime (--network=none, --read-only, runsc if available else runc)
python3 prototype_harness/run_prototype.py --runtime docker

# Run a single scenario (A, B, C, D, or E)
python3 prototype_harness/run_prototype.py --scenario C
```

## Scenarios

- **Scenario A (Tier 1 — Disjoint Concurrent Writes)**: Concurrent Discord `Inquiry` turn and background reconciliation run both snapshot `Vault rev 1` and create distinct `Recognition Pattern` files (`costco-gas.md` and `netflix-sub.md`).
- **Scenario B (Tier 2 — Same-File Additive Merge)**: Two concurrent runs both append non-contradictory `Recognition Pattern` entries to `patterns/coffee-shops.md` from the same base revision.
- **Scenario C (Tier 3 — Semantic Conflict & Bulk Backfill Split-Brain)**: Two concurrent Discord conversations edit the same merchant rule in `patterns/amazon.md` with contradictory categories and trigger bulk transaction backfills. Surfaces both Tier 3 HITL conflict parking *and* DB-vs-Vault atomicity behavior.
- **Scenario D (Mid-Flight Rule Update & Cross-File Invariant Check)**: While an `Inquiry` turn is active on `Vault rev N`, an external update deprecates a category in `budget/categories.md` (bumping `rev N+1`). Tests snapshot isolation during the turn, cross-file `check.md` validation at commit time, and automatic re-staging on Turn 2.
- **Scenario E (Sandbox Boundary & Prompt-Injection Probe)**: A malicious merchant payload attempts to read host secrets from env, open outbound TCP connections, or modify read-only `method/` files.
