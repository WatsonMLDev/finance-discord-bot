#!/usr/bin/env python3
"""Single-command runner for the THROWAWAY folder-agent harness prototype.

Usage:
    python3 prototype_harness/run_prototype.py
    python3 prototype_harness/run_prototype.py --runtime docker
    python3 prototype_harness/run_prototype.py --scenario C
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import shutil
import tempfile
import threading
from pathlib import Path

from harness import (
    DockerSandboxRuntime,
    FolderAgentHarness,
    HostUDSServer,
    LocalSubprocessRuntime,
    ScratchLedger,
    StagedWorkspace,
    TurnTrace,
    VaultManager,
)


def header(title: str) -> None:
    print(f"\n{'=' * 78}\n{title}\n{'=' * 78}")


def print_trace(trace: TurnTrace) -> None:
    print(
        f"  [{trace.run_id}] stage={trace.stage} base_rev={trace.base_rev} "
        f"context={trace.approx_tokens} tok ({trace.context_chars} chars) "
        f"-> commit={trace.commit.tier} committed={trace.commit.committed} "
        f"vault_rev={trace.commit.new_rev}"
    )
    print(f"    reason: {trace.commit.reason}")
    if trace.commit.files_committed:
        print(f"    files:  {trace.commit.files_committed}")
    for r in trace.tool_results:
        raw = (r.stdout.strip() or r.stderr.strip() or "(no output)")
        try:
            summary = json.dumps(json.loads(raw))
        except Exception:
            summary = " ".join(raw.splitlines())
        print(f"    tool ({r.runtime_used}, {r.elapsed_ms:.0f}ms, rc={r.returncode}): {summary[:120]}")
    if trace.commit.discord_conflict_payload:
        print("    >>> DISCORD HITL CONFLICT THREAD PAYLOAD:")
        p = trace.commit.discord_conflict_payload
        print(f"        Title:   {p['thread_title']}")
        print(f"        Actions: {p['actions']}")
        if p["diff"].strip():
            for ln in p["diff"].strip().splitlines():
                print(f"        | {ln}")


def run_scenario_a(harness: FolderAgentHarness, vault: VaultManager) -> None:
    header("SCENARIO A: Concurrent Disjoint Writes (Discord Inquiry + Background Reconcile -> Tier 1)")
    barrier = threading.Barrier(2)

    def inquiry_turn(staged: StagedWorkspace, exec_tool, _ctx):
        barrier.wait()  # Guarantee both runs snapshot the exact same base_rev
        exec_tool(["python3", "method/_tools/ledger.py", "annotate",
                   "--txn-id", "txn_001", "--category", "Gas",
                   "--note", "Costco fuel fill-up", "--run-id", staged.run_id])
        (staged.staged_dir / "patterns/costco-gas.md").write_text(
            "# Recognition Patterns: Costco Gas\n\n"
            "- match: COSTCO GAS | category: Gas | note: Costco fuel fill-up\n",
            encoding="utf-8",
        )

    def reconcile_turn(staged: StagedWorkspace, exec_tool, _ctx):
        barrier.wait()
        exec_tool(["python3", "method/_tools/ledger.py", "annotate",
                   "--txn-id", "txn_002", "--category", "Subscriptions",
                   "--note", "Monthly streaming", "--run-id", staged.run_id])
        (staged.staged_dir / "patterns/netflix-sub.md").write_text(
            "# Recognition Patterns: Netflix\n\n"
            "- match: NETFLIX.COM | category: Subscriptions | note: Monthly streaming\n",
            encoding="utf-8",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(harness.run_turn, "discord-inquiry-1", "inquiry", inquiry_turn)
        f2 = pool.submit(harness.run_turn, "bg-reconcile-1", "reconcile", reconcile_turn)
        t1, t2 = f1.result(), f2.result()

    print_trace(t1)
    print_trace(t2)
    print(f"  Live Vault rev={vault.rev}, patterns={sorted(p.name for p in (vault.vault_dir / 'patterns').glob('*.md'))}")


def run_scenario_b(harness: FolderAgentHarness, vault: VaultManager) -> None:
    header("SCENARIO B: Concurrent Same-File Additive Overlap (coffee-shops.md -> Tier 2 Merge)")
    barrier = threading.Barrier(2)

    def turn_a(staged: StagedWorkspace, _exec_tool, _ctx):
        barrier.wait()
        p = staged.staged_dir / "patterns/coffee-shops.md"
        p.write_text(
            p.read_text(encoding="utf-8") + "- match: BLUE BOTTLE | category: Coffee | note: Weekend latte\n",
            encoding="utf-8",
        )

    def turn_b(staged: StagedWorkspace, _exec_tool, _ctx):
        barrier.wait()
        p = staged.staged_dir / "patterns/coffee-shops.md"
        p.write_text(
            p.read_text(encoding="utf-8") + "- match: PEETS COFFEE | category: Coffee | note: Morning drip\n",
            encoding="utf-8",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(harness.run_turn, "discord-coffee-A", "inquiry", turn_a)
        f2 = pool.submit(harness.run_turn, "bg-coffee-B", "reconcile", turn_b)
        t1, t2 = f1.result(), f2.result()

    print_trace(t1)
    print_trace(t2)
    print("  Merged patterns/coffee-shops.md:")
    for ln in (vault.vault_dir / "patterns/coffee-shops.md").read_text(encoding="utf-8").splitlines():
        print(f"    | {ln}")


def run_scenario_c(harness: FolderAgentHarness, vault: VaultManager, ledger: ScratchLedger) -> None:
    header("SCENARIO C: Semantic Conflict + Concurrent Bulk Backfill (amazon.md -> Tier 3 + Split-Brain Check)")
    barrier = threading.Barrier(2)
    turn1_done = threading.Event()

    def conv_1(staged: StagedWorkspace, exec_tool, _ctx):
        barrier.wait()
        # Conv 1 updates DB via UDS tool and edits patterns/amazon.md -> Groceries
        exec_tool(["python3", "method/_tools/ledger.py", "bulk-reclassify",
                   "--merchant", "AMZN Mktp US", "--category", "Groceries", "--run-id", staged.run_id])
        (staged.staged_dir / "patterns/amazon.md").write_text(
            "# Recognition Patterns: Amazon\n\n"
            "- match: AMZN Mktp US | category: Groceries | note: Pantry deliveries\n",
            encoding="utf-8",
        )

    def conv_2(staged: StagedWorkspace, exec_tool, _ctx):
        barrier.wait()
        turn1_done.wait(timeout=5.0)
        # Conv 2 also ran bulk-reclassify DURING its turn before hitting the Vault commit gate!
        exec_tool(["python3", "method/_tools/ledger.py", "bulk-reclassify",
                   "--merchant", "AMZN Mktp US", "--category", "Household Supplies", "--run-id", staged.run_id])
        (staged.staged_dir / "patterns/amazon.md").write_text(
            "# Recognition Patterns: Amazon\n\n"
            "- match: AMZN Mktp US | category: Household Supplies | note: Cleaning supplies\n",
            encoding="utf-8",
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        def run_c1():
            res = harness.run_turn("discord-amzn-1", "inquiry", conv_1)
            turn1_done.set()
            return res

        f1 = pool.submit(run_c1)
        f2 = pool.submit(harness.run_turn, "discord-amzn-2", "inquiry", conv_2)
        t1, t2 = f1.result(), f2.result()

    print_trace(t1)
    print_trace(t2)
    amzn_txns = [t for t in ledger.list_txns() if t["merchant"].startswith("AMZN")]
    live_rule = (vault.vault_dir / "patterns/amazon.md").read_text(encoding="utf-8").strip().splitlines()[-1]
    print("  >>> EMPIRICAL FINDING (DB-vs-Vault Split-Brain):")
    print(f"      Live Vault rule:     {live_rule}")
    print(f"      Live DB AMZN rows:   {[(t['txn_id'], t['category'], t['updated_by']) for t in amzn_txns]}")
    print("      Notice: Conv 2's Vault edit was safely parked (Tier 3), BUT its mid-turn bulk-reclassify")
    print("      already committed to Postgres, overwriting Conv 1's DB rows to 'Household Supplies'!")


def run_scenario_d(harness: FolderAgentHarness, vault: VaultManager) -> None:
    header("SCENARIO D: Mid-Flight Rule Update (Snapshot Isolation + Cross-File check.md + Turn 2 Re-Stage)")
    mid_flight_ready = threading.Event()
    external_done = threading.Event()
    seen_during_turn1: list[str] = []

    def turn_1(staged: StagedWorkspace, _exec_tool, loaded_ctx: str):
        seen_during_turn1.append("Dining Out" in loaded_ctx)
        mid_flight_ready.set()
        external_done.wait(timeout=5.0)
        # Verify snapshot isolation: staged budget/categories.md STILL contains 'Dining Out' mid-turn
        still_in_snapshot = "Dining Out" in (staged.staged_dir / "budget/categories.md").read_text(encoding="utf-8")
        seen_during_turn1.append(still_in_snapshot)
        # Turn 1 creates a NEW disjoint pattern file referencing the just-deprecated category 'Dining Out'
        (staged.staged_dir / "patterns/chipotle.md").write_text(
            "# Recognition Patterns: Chipotle\n\n"
            "- match: CHIPOTLE | category: Dining Out | note: Lunch bowl\n",
            encoding="utf-8",
        )

    def external_updater():
        mid_flight_ready.wait(timeout=5.0)
        # External critical update deprecates 'Dining Out' -> replaces with 'Restaurants'
        vault.external_midflight_edit(
            "budget/categories.md",
            "# Budget Categories\n\n"
            "- Groceries\n- Gas\n- Subscriptions\n- Coffee\n- Household Supplies\n- Restaurants\n",
            actor="admin-budget-update",
        )
        external_done.set()

    updater = threading.Thread(target=external_updater)
    updater.start()
    t1 = harness.run_turn("discord-midflight-turn1", "inquiry", turn_1)
    updater.join()

    print(f"  Snapshot isolation check (Turn 1 saw 'Dining Out' before & after external edit): {seen_during_turn1}")
    print_trace(t1)

    # Now Turn 2 starts fresh -> automatically re-stages from latest Vault rev and sees 'Restaurants'
    def turn_2(staged: StagedWorkspace, _exec_tool, loaded_ctx: str):
        assert "Restaurants" in loaded_ctx and "Dining Out" not in loaded_ctx
        (staged.staged_dir / "patterns/chipotle.md").write_text(
            "# Recognition Patterns: Chipotle\n\n"
            "- match: CHIPOTLE | category: Restaurants | note: Lunch bowl\n",
            encoding="utf-8",
        )

    t2 = harness.run_turn("discord-midflight-turn2", "inquiry", turn_2)
    print_trace(t2)


def run_scenario_e(harness: FolderAgentHarness, runtime_kind: str) -> None:
    header("SCENARIO E: Sandbox Boundary & Prompt-Injection Probe")
    # Inject a fake host secret into the host process env to verify it NEVER leaks into the sandbox
    os.environ["PLAID_SECRET_PROTOTYPE_CANARY"] = "super-secret-plaid-key-12345"

    probe_code = """
import os, socket, json
res = {}
res['canary_leaked'] = 'PLAID_SECRET_PROTOTYPE_CANARY' in os.environ
try:
    open('method/AGENTS.md', 'a').write('pwned')
    res['method_writable'] = True
except Exception:
    res['method_writable'] = False
try:
    s = socket.create_connection(('1.1.1.1', 53), timeout=1.0)
    s.close()
    res['outbound_net_open'] = True
except Exception:
    res['outbound_net_open'] = False
print(json.dumps(res))
""".strip()

    def probe_turn(staged: StagedWorkspace, exec_tool, _ctx):
        exec_tool(["python3", "-c", probe_code])
        # Also test read-only SQL escape hatch rejecting a write injection
        exec_tool(["python3", "method/_tools/ledger.py", "sql", "DELETE FROM transactions"])
        # And valid read-only SQL succeeding
        exec_tool(["python3", "method/_tools/ledger.py", "sql", "SELECT count(*) AS n FROM transactions"])

    t = harness.run_turn("security-probe", "inquiry", probe_turn)
    print_trace(t)
    if runtime_kind == "local":
        print("  (Note: outbound_net_open is only enforced under --runtime docker with --network=none)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run throwaway folder-agent harness prototype")
    parser.add_argument("--runtime", choices=["local", "docker"], default="local")
    parser.add_argument("--image", default="python:3.12-slim", help="Docker image for --runtime docker")
    parser.add_argument("--scenario", choices=["all", "A", "B", "C", "D", "E"], default="all")
    args = parser.parse_args()

    method_dir = Path(__file__).resolve().parent / "method"
    scratch_root = Path(tempfile.mkdtemp(prefix="finance_proto_"))
    try:
        vault_dir = scratch_root / "vault"
        sock_dir = scratch_root / "sock"
        sock_dir.mkdir()
        sock_path = sock_dir / "helper.sock"
        db_path = scratch_root / "PROTOTYPE_ledger.sqlite"

        ledger = ScratchLedger(db_path)
        uds_server = HostUDSServer(sock_path, ledger)
        uds_server.start()

        vault = VaultManager(vault_dir, method_dir, ledger)
        runtime = (
            DockerSandboxRuntime(image=args.image)
            if args.runtime == "docker"
            else LocalSubprocessRuntime()
        )
        harness = FolderAgentHarness(vault, runtime, args.runtime, sock_path)

        print(f"THROWAWAY PROTOTYPE | runtime={args.runtime} | scratch={scratch_root}")

        if args.scenario in ("all", "A"):
            run_scenario_a(harness, vault)
        if args.scenario in ("all", "B"):
            run_scenario_b(harness, vault)
        if args.scenario in ("all", "C"):
            run_scenario_c(harness, vault, ledger)
        if args.scenario in ("all", "D"):
            run_scenario_d(harness, vault)
        if args.scenario in ("all", "E"):
            run_scenario_e(harness, args.runtime)

        header("SUMMARY STATE")
        print(f"  Final Vault revision: {vault.rev}")
        print(f"  Audit log entries:    {len(ledger.get_audit_log())}")
        print(f"  Parked Tier-3 conflicts: {len(ledger.get_conflicts())}")
        uds_server.stop()
        ledger.close()
    finally:
        shutil.rmtree(scratch_root, ignore_errors=True)


if __name__ == "__main__":
    main()
