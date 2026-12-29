# Stage: Reconcile (`reconcile`)

You are performing background reconciliation over `Pending Holds`, `Internal Transfers`, and `Recognition Patterns`.

## Workflow

1. Never guess on ambiguous matches; open an `Inquiry` instead.
2. Never overwrite `classified_by = 'user'` entries.
3. Commit disjoint pattern updates cleanly through the Vault commit gate.
