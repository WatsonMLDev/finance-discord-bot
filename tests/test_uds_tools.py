"""Integration tests for HTTP-over-UDS tool helper and stdlib-only CLI scripts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import psycopg
import pytest

from finance_bot.db.migrations import apply_migrations
from finance_bot.uds import HostToolServer, apply_write_intents
from tests.conftest import IsolatedDatabase

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "method" / "_tools"


def _run_tool(
    script_name: str,
    args: list[str],
    *,
    socket_path: Path,
    use_flag: bool = False,
) -> subprocess.CompletedProcess[str]:
    script = TOOLS_DIR / script_name
    cmd = [sys.executable, str(script)]
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    if use_flag:
        cmd.extend(["--socket", str(socket_path)])
    else:
        env["FINANCE_TOOL_SOCKET"] = str(socket_path)
    cmd.extend(args)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


def _seed_sample_ledger(admin_dsn: str) -> dict[str, str]:
    """Insert a minimal Plaid item, accounts, and ledger entries for testing."""
    with psycopg.connect(admin_dsn) as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO plaid_items (item_id, institution_id, institution_name, cursor, status)
                VALUES ('item_1', 'ins_1', 'PNC Bank', 'super-secret-cursor-xyz', 'active')
                """
            )
            conn.execute(
                """
                INSERT INTO linked_accounts (
                    linked_account_id, item_id, name, official_name, mask,
                    type, subtype, current_balance, available_balance, iso_currency_code
                )
                VALUES
                    ('acc_chk', 'item_1', 'Checking', 'Virtual Wallet Checking', '1234',
                     'depository', 'checking', 2500.00, 2400.00, 'USD'),
                    ('acc_cc', 'item_1', 'Visa Card', 'Cash Rewards Visa', '5678',
                     'credit', 'credit card', 450.00, 4550.00, 'USD')
                """
            )
            e1 = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    original_description, plaid_name, merchant_name,
                    personal_finance_category_primary, personal_finance_category_detailed,
                    personal_finance_category_confidence, payment_channel
                )
                VALUES (
                    'plaid_tx_1', 'acc_cc', 'posted', 54.20, '2026-01-15',
                    'COSTCO GAS #1142 PITTSBURGH PA', 'Costco Gas', 'Costco',
                    'TRANSPORTATION', 'TRANSPORTATION_GAS', 'HIGH', 'in store'
                )
                RETURNING entry_id
                """
            ).fetchone()[0]
            e2 = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    original_description, plaid_name, merchant_name,
                    category, merchant_display, classified_by, pattern_ref
                )
                VALUES (
                    'plaid_tx_2', 'acc_cc', 'posted', 15.99, '2026-01-16',
                    'NETFLIX.COM LOS GATOS CA', 'Netflix', 'Netflix',
                    'entertainment/streaming', 'Netflix', 'pattern', 'netflix-streaming'
                )
                RETURNING entry_id
                """
            ).fetchone()[0]
            e_hold = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    original_description, plaid_name, merchant_name
                )
                VALUES (
                    'plaid_hold_1', 'acc_cc', 'pending', 40.00, '2026-01-17',
                    'BISTRO 42 AUTH HOLD', 'Bistro 42', 'Bistro 42'
                )
                RETURNING entry_id
                """
            ).fetchone()[0]
            e_posted = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    original_description, plaid_name, merchant_name
                )
                VALUES (
                    'plaid_post_1', 'acc_cc', 'posted', 48.00, '2026-01-18',
                    'BISTRO 42 PITTSBURGH PA', 'Bistro 42', 'Bistro 42'
                )
                RETURNING entry_id
                """
            ).fetchone()[0]
            e_out = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    original_description, plaid_name, merchant_name
                )
                VALUES (
                    'plaid_xfer_out', 'acc_chk', 'posted', 300.00, '2026-01-19',
                    'ONLINE PAYMENT TO XXXXX5678', 'Online Payment', NULL
                )
                RETURNING entry_id
                """
            ).fetchone()[0]
            e_in = conn.execute(
                """
                INSERT INTO ledger_entries (
                    plaid_transaction_id, linked_account_id, status, amount, date,
                    original_description, plaid_name, merchant_name
                )
                VALUES (
                    'plaid_xfer_in', 'acc_cc', 'posted', -300.00, '2026-01-19',
                    'PAYMENT THANK YOU XXXXX1234', 'Payment Thank You', NULL
                )
                RETURNING entry_id
                """
            ).fetchone()[0]
    return {
        "e1": str(e1),
        "e2": str(e2),
        "e_hold": str(e_hold),
        "e_posted": str(e_posted),
        "e_out": str(e_out),
        "e_in": str(e_in),
    }


def test_sql_read_executes_under_ro_role_with_guards_and_socket_permissions(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    _seed_sample_ledger(isolated_pg_db.admin_dsn)

    sock_dir = tmp_path / "run_sock"
    sock_path = sock_dir / "tool.sock"

    with HostToolServer(
        socket_path=sock_path,
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
    ):
        # Socket permissions must be 0o666 inside private per-run directory
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o666
        assert stat.S_IMODE(sock_dir.stat().st_mode) == 0o700

        # 1. Basic SELECT succeeds via env var
        proc = _run_tool(
            "sql_read.py",
            ["SELECT linked_account_id, mask FROM linked_accounts ORDER BY linked_account_id"],
            socket_path=sock_path,
        )
        assert proc.returncode == 0, proc.stderr
        data = json.loads(proc.stdout)
        assert data["row_count"] == 2
        assert data["truncated"] is False
        assert data["rows"][0]["linked_account_id"] == "acc_cc"
        assert data["rows"][1]["mask"] == "1234"

        # 1b. Basic SELECT also succeeds via --query flag form
        proc_flag = _run_tool(
            "sql_read.py",
            ["--query", "SELECT linked_account_id FROM linked_accounts ORDER BY linked_account_id"],
            socket_path=sock_path,
        )
        assert proc_flag.returncode == 0, proc_flag.stderr
        assert json.loads(proc_flag.stdout)["row_count"] == 2

        # 2. Verify READ ONLY transaction & 5000ms statement_timeout via --socket flag
        proc_cfg = _run_tool(
            "sql_read.py",
            [
                "SELECT current_setting('transaction_read_only') AS ro, "
                "current_setting('statement_timeout') AS timeout"
            ],
            socket_path=sock_path,
            use_flag=True,
        )
        assert proc_cfg.returncode == 0, proc_cfg.stderr
        cfg_row = json.loads(proc_cfg.stdout)["rows"][0]
        assert cfg_row["ro"] == "on"
        assert cfg_row["timeout"] == "5s"

        # 3. Non-secret plaid_sync_status view is readable, but plaid_items (with cursor) is blocked
        proc_view = _run_tool(
            "sql_read.py",
            ["SELECT item_id, institution_name, status FROM plaid_sync_status"],
            socket_path=sock_path,
        )
        assert proc_view.returncode == 0, proc_view.stderr
        assert json.loads(proc_view.stdout)["rows"][0]["item_id"] == "item_1"

        proc_secret = _run_tool(
            "sql_read.py",
            ["SELECT cursor FROM plaid_items"],
            socket_path=sock_path,
        )
        assert proc_secret.returncode != 0
        assert "super-secret-cursor-xyz" not in proc_secret.stdout
        assert "super-secret-cursor-xyz" not in proc_secret.stderr

        # 4. Write statements are rejected
        proc_write = _run_tool(
            "sql_read.py",
            ["DELETE FROM ledger_entries"],
            socket_path=sock_path,
        )
        assert proc_write.returncode != 0

        # 5. Row cap enforcement (default 200, max 1000, custom --limit)
        proc_cap = _run_tool(
            "sql_read.py",
            ["--limit", "2", "SELECT generate_series(1, 5) AS n"],
            socket_path=sock_path,
        )
        assert proc_cap.returncode == 0, proc_cap.stderr
        cap_data = json.loads(proc_cap.stdout)
        assert cap_data["row_count"] == 2
        assert cap_data["truncated"] is True
        assert cap_data["limit"] == 2

        proc_max = _run_tool(
            "sql_read.py",
            ["--limit", "5000", "SELECT generate_series(1, 1005) AS n"],
            socket_path=sock_path,
        )
        assert proc_max.returncode == 0, proc_max.stderr
        max_data = json.loads(proc_max.stdout)
        assert max_data["row_count"] == 1000
        assert max_data["truncated"] is True
        assert max_data["limit"] == 1000


def test_ledger_query_supports_all_nine_read_subcommands(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    ids = _seed_sample_ledger(isolated_pg_db.admin_dsn)

    # Seed an annotation, flag, transfer, inquiry, and audit log row so all 9 queries return real rows
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            conn.execute(
                """
                INSERT INTO entry_annotations (entry_id, body, created_by)
                VALUES (%s, 'Work trip fuel', 'user')
                """,
                (ids["e1"],),
            )
            conn.execute(
                """
                INSERT INTO entry_flags (entry_id, flag_type, status, reason)
                VALUES (%s, 'reimbursable', 'active', 'Client site visit')
                """,
                (ids["e1"],),
            )
            transfer_id = conn.execute(
                """
                INSERT INTO internal_transfers (out_entry_id, in_entry_id, match_method, status, decided_by)
                VALUES (%s, %s, 'mask_only', 'auto_matched', 'sync')
                RETURNING transfer_id
                """,
                (ids["e_out"], ids["e_in"]),
            ).fetchone()[0]
            conn.execute(
                """
                INSERT INTO inquiries (entry_id, kind, reason, status)
                VALUES (%s, 'unclassified_high_amount', 'Needs category', 'open')
                """,
                (ids["e1"],),
            )
            conn.execute(
                """
                INSERT INTO ledger_audit_log (run_id, entry_id, action, reason, pattern_ref)
                VALUES ('run_seed', %s, 'classify', 'Seed pattern', 'netflix-streaming')
                """,
                (ids["e2"],),
            )

    sock_path = tmp_path / "run_sock" / "tool.sock"
    with HostToolServer(
        socket_path=sock_path,
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
    ):
        # 1. accounts
        r_acc = _run_tool("ledger_query.py", ["accounts"], socket_path=sock_path)
        assert r_acc.returncode == 0, r_acc.stderr
        accounts = json.loads(r_acc.stdout)["accounts"]
        assert len(accounts) == 2
        assert {a["linked_account_id"] for a in accounts} == {"acc_chk", "acc_cc"}

        # 2. list (with category filter)
        r_list = _run_tool(
            "ledger_query.py",
            ["list", "--category", "entertainment/streaming"],
            socket_path=sock_path,
        )
        assert r_list.returncode == 0, r_list.stderr
        entries = json.loads(r_list.stdout)["entries"]
        assert len(entries) == 1
        assert entries[0]["entry_id"] == ids["e2"]

        # 3. get (includes annotations, flags, inquiries, transfers)
        r_get = _run_tool(
            "ledger_query.py",
            ["get", "--entry-id", ids["e1"]],
            socket_path=sock_path,
        )
        assert r_get.returncode == 0, r_get.stderr
        detail = json.loads(r_get.stdout)
        assert detail["entry"]["entry_id"] == ids["e1"]
        assert len(detail["annotations"]) == 1
        assert detail["annotations"][0]["body"] == "Work trip fuel"
        assert len(detail["flags"]) == 1
        assert detail["flags"][0]["flag_type"] == "reimbursable"
        assert len(detail["inquiries"]) == 1

        # 4. search (across original_description / plaid_name / merchant_name)
        r_search = _run_tool(
            "ledger_query.py",
            ["search", "COSTCO GAS"],
            socket_path=sock_path,
        )
        assert r_search.returncode == 0, r_search.stderr
        hits = json.loads(r_search.stdout)["entries"]
        assert len(hits) == 1
        assert hits[0]["entry_id"] == ids["e1"]

        # 5. unexplained (uncategorized or open inquiry; excludes already-classified e2)
        r_unexp = _run_tool(
            "ledger_query.py",
            ["unexplained"],
            socket_path=sock_path,
        )
        assert r_unexp.returncode == 0, r_unexp.stderr
        unexp_ids = {e["entry_id"] for e in json.loads(r_unexp.stdout)["entries"]}
        assert ids["e1"] in unexp_ids
        assert ids["e2"] not in unexp_ids

        # 6. transfers
        r_xfer = _run_tool(
            "ledger_query.py",
            ["transfers", "--status", "auto_matched"],
            socket_path=sock_path,
        )
        assert r_xfer.returncode == 0, r_xfer.stderr
        xfers = json.loads(r_xfer.stdout)["transfers"]
        assert len(xfers) == 1
        assert xfers[0]["transfer_id"] == str(transfer_id)

        # 7. flags
        r_flags = _run_tool(
            "ledger_query.py",
            ["flags", "--status", "active", "--flag-type", "reimbursable"],
            socket_path=sock_path,
        )
        assert r_flags.returncode == 0, r_flags.stderr
        flags = json.loads(r_flags.stdout)["flags"]
        assert len(flags) == 1
        assert flags[0]["entry_id"] == ids["e1"]

        # 8. inquiries
        r_inq = _run_tool(
            "ledger_query.py",
            ["inquiries", "--status", "open"],
            socket_path=sock_path,
        )
        assert r_inq.returncode == 0, r_inq.stderr
        inqs = json.loads(r_inq.stdout)["inquiries"]
        assert len(inqs) == 1
        assert inqs[0]["entry_id"] == ids["e1"]

        # 9. audit
        r_audit = _run_tool(
            "ledger_query.py",
            ["audit", "--pattern-ref", "netflix-streaming"],
            socket_path=sock_path,
        )
        assert r_audit.returncode == 0, r_audit.stderr
        audits = json.loads(r_audit.stdout)["audit_log"]
        assert len(audits) == 1
        assert audits[0]["entry_id"] == ids["e2"]
        assert audits[0]["action"] == "classify"


def test_ledger_mutate_stages_write_intents_without_committing_and_requires_reason(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    ids = _seed_sample_ledger(isolated_pg_db.admin_dsn)

    sock_path = tmp_path / "run_sock" / "tool.sock"
    with HostToolServer(
        socket_path=sock_path,
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        run_id="run_stage_test",
    ) as server:
        # Missing --reason is rejected by CLI
        r_no_reason = _run_tool(
            "ledger_mutate.py",
            ["classify", "--entry-id", ids["e1"], "--category", "transportation/gas"],
            socket_path=sock_path,
        )
        assert r_no_reason.returncode != 0

        # Whitespace-only --reason is rejected by host server
        r_blank_reason = _run_tool(
            "ledger_mutate.py",
            [
                "classify",
                "--entry-id",
                ids["e1"],
                "--category",
                "transportation/gas",
                "--reason",
                "   ",
            ],
            socket_path=sock_path,
        )
        assert r_blank_reason.returncode != 0

        # Valid classify + annotate stage intents in memory without modifying Postgres
        r_cls = _run_tool(
            "ledger_mutate.py",
            [
                "classify",
                "--entry-id",
                ids["e1"],
                "--category",
                "transportation/gas",
                "--merchant-display",
                "Costco Gas",
                "--classified-by",
                "pattern",
                "--pattern-ref",
                "costco-gas",
                "--reason",
                "Matched Costco Gas pattern",
            ],
            socket_path=sock_path,
        )
        assert r_cls.returncode == 0, r_cls.stderr
        cls_out = json.loads(r_cls.stdout)
        assert cls_out["staged"] is True
        assert cls_out["action"] == "classify"
        assert cls_out["pattern_ref"] == "costco-gas"
        assert cls_out["pending_count"] == 1

        r_ann = _run_tool(
            "ledger_mutate.py",
            [
                "annotate",
                "--entry-id",
                ids["e1"],
                "--body",
                "Filled up tank before road trip",
                "--reason",
                "User clarification in Discord",
            ],
            socket_path=sock_path,
        )
        assert r_ann.returncode == 0, r_ann.stderr
        assert json.loads(r_ann.stdout)["pending_count"] == 2

        # Verify Postgres is UNTOUCHED (no split-brain before commit gate!)
        with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
            cat = conn.execute(
                "SELECT category FROM ledger_entries WHERE entry_id = %s",
                (ids["e1"],),
            ).fetchone()[0]
            ann_cnt = conn.execute("SELECT count(*) FROM entry_annotations").fetchone()[0]
            audit_cnt = conn.execute("SELECT count(*) FROM ledger_audit_log").fetchone()[0]
        assert cat is None
        assert ann_cnt == 0
        assert audit_cnt == 0

        # Server exposes staged intents for the commit gate to drain/discard
        intents = server.staged_intents()
        assert len(intents) == 2
        assert intents[0].action == "classify"
        assert intents[0].reason == "Matched Costco Gas pattern"
        assert intents[0].pattern_ref == "costco-gas"
        assert intents[1].action == "annotate"

        server.clear_staged_intents()
        assert server.staged_intents() == []


def test_apply_write_intents_executes_all_ten_mutations_with_audit_log_and_hold_reparenting(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    ids = _seed_sample_ledger(isolated_pg_db.admin_dsn)

    sock_path = tmp_path / "run_sock" / "tool.sock"
    with HostToolServer(
        socket_path=sock_path,
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        run_id="run_apply_all",
    ) as server:
        # Stage 1: annotate on hold (so we can verify re-parenting in link-hold)
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "annotate",
                    "--entry-id",
                    ids["e_hold"],
                    "--body",
                    "Team dinner pre-tip",
                    "--reason",
                    "User noted dinner hold",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        # Stage 2: flag on hold (also re-parented to posted!)
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "flag",
                    "--entry-id",
                    ids["e_hold"],
                    "--flag-type",
                    "reimbursable",
                    "--reason",
                    "Company dinner",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        # Stage 3: open-inquiry on hold (also re-parented to posted!)
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "open-inquiry",
                    "--entry-id",
                    ids["e_hold"],
                    "--kind",
                    "hold_drift",
                    "--reason",
                    "Tip increased total",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        # Stage 4: link-hold (supersedes hold and re-parents annotation, flag, inquiry)
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "link-hold",
                    "--hold-entry-id",
                    ids["e_hold"],
                    "--posted-entry-id",
                    ids["e_posted"],
                    "--reason",
                    "User confirmed Bistro 42 settlement",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        # Stage 5: classify e1 (as user)
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "classify",
                    "--entry-id",
                    ids["e1"],
                    "--category",
                    "transportation/gas",
                    "--merchant-display",
                    "Costco Gas",
                    "--classified-by",
                    "user",
                    "--reason",
                    "User confirmed gas",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        # Stage 6: bulk-reclassify matching Bistro (should NOT touch user-classified e1)
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "bulk-reclassify",
                    "--match-text",
                    "BISTRO 42",
                    "--category",
                    "food/dining",
                    "--merchant-display",
                    "Bistro 42",
                    "--classified-by",
                    "pattern",
                    "--pattern-ref",
                    "bistro-42",
                    "--reason",
                    "Apply Bistro 42 pattern",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        # Stage 7: pair-transfer
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "pair-transfer",
                    "--out-entry-id",
                    ids["e_out"],
                    "--in-entry-id",
                    ids["e_in"],
                    "--match-method",
                    "manual",
                    "--status",
                    "confirmed",
                    "--reason",
                    "Visa autopay transfer",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        intents_phase1 = server.drain_staged_intents()
        assert len(intents_phase1) == 7

        # Apply phase 1 inside a single Postgres transaction (like #16 commit gate)
        with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
            with conn.transaction():
                results1 = apply_write_intents(conn, intents_phase1, run_id="run_apply_all")

        assert len(results1) == 7
        assert all(r["action"] for r in results1)

        # Fetch created transfer_id, flag_id, inquiry_id for phase 2 (unflag, unpair-transfer, resolve-inquiry)
        with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
            hold_row = conn.execute(
                "SELECT status, superseded_by_entry_id FROM ledger_entries WHERE entry_id = %s",
                (ids["e_hold"],),
            ).fetchone()
            assert hold_row[0] == "superseded"
            assert str(hold_row[1]) == ids["e_posted"]

            # Annotation, flag, inquiry were re-parented to e_posted!
            ann_entry = conn.execute(
                "SELECT entry_id FROM entry_annotations WHERE body = 'Team dinner pre-tip'"
            ).fetchone()[0]
            assert str(ann_entry) == ids["e_posted"]

            flag_row = conn.execute(
                "SELECT flag_id, entry_id, status FROM entry_flags WHERE flag_type = 'reimbursable'"
            ).fetchone()
            assert str(flag_row[1]) == ids["e_posted"]
            assert flag_row[2] == "active"
            flag_id = str(flag_row[0])

            inq_row = conn.execute(
                "SELECT inquiry_id, entry_id, status FROM inquiries WHERE kind = 'hold_drift'"
            ).fetchone()
            assert str(inq_row[1]) == ids["e_posted"]
            assert inq_row[2] == "open"
            inquiry_id = str(inq_row[0])

            posted_cls = conn.execute(
                "SELECT category, merchant_display, classified_by, pattern_ref "
                "FROM ledger_entries WHERE entry_id = %s",
                (ids["e_posted"],),
            ).fetchone()
            assert posted_cls == ("food/dining", "Bistro 42", "pattern", "bistro-42")

            transfer_id = str(
                conn.execute(
                    "SELECT transfer_id FROM internal_transfers WHERE out_entry_id = %s AND in_entry_id = %s",
                    (ids["e_out"], ids["e_in"]),
                ).fetchone()[0]
            )

        # Stage phase 2: unflag, unpair-transfer, resolve-inquiry
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "unflag",
                    "--flag-id",
                    flag_id,
                    "--resolution",
                    "reimbursed",
                    "--reason",
                    "Expense report paid",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "unpair-transfer",
                    "--transfer-id",
                    transfer_id,
                    "--reason",
                    "User said not a transfer",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )
        assert (
            _run_tool(
                "ledger_mutate.py",
                [
                    "resolve-inquiry",
                    "--inquiry-id",
                    inquiry_id,
                    "--status",
                    "resolved",
                    "--reason",
                    "Hold linked and categorized",
                ],
                socket_path=sock_path,
            ).returncode
            == 0
        )

        intents_phase2 = server.drain_staged_intents()
        assert len(intents_phase2) == 3

        with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
            with conn.transaction():
                results2 = apply_write_intents(conn, intents_phase2, run_id="run_apply_all")

        assert len(results2) == 3

        with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
            f_after = conn.execute(
                "SELECT status, resolution, resolved_at FROM entry_flags WHERE flag_id = %s",
                (flag_id,),
            ).fetchone()
            assert f_after[0] == "resolved"
            assert f_after[1] == "reimbursed"
            assert f_after[2] is not None

            t_after = conn.execute(
                "SELECT status FROM internal_transfers WHERE transfer_id = %s",
                (transfer_id,),
            ).fetchone()[0]
            assert t_after == "rejected"

            i_after = conn.execute(
                "SELECT status, resolved_at FROM inquiries WHERE inquiry_id = %s",
                (inquiry_id,),
            ).fetchone()
            assert i_after[0] == "resolved"
            assert i_after[1] is not None

            # Verify ledger_audit_log recorded every single mutation action
            actions = [
                row[0]
                for row in conn.execute(
                    "SELECT action FROM ledger_audit_log WHERE run_id = 'run_apply_all'"
                ).fetchall()
            ]
            for expected_action in (
                "annotate",
                "flag",
                "open-inquiry",
                "link-hold",
                "classify",
                "bulk-reclassify",
                "pair-transfer",
                "unflag",
                "unpair-transfer",
                "resolve-inquiry",
            ):
                assert expected_action in actions


def test_method_tools_are_strictly_stdlib_only_with_no_db_credentials() -> None:
    import ast

    expected_scripts = ("ledger_query.py", "ledger_mutate.py", "sql_read.py")
    for name in expected_scripts:
        path = TOOLS_DIR / name
        assert path.is_file(), f"missing tool script: {path}"
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    assert top in sys.stdlib_module_names, f"{name} imports non-stdlib module: {top}"
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    top = node.module.split(".")[0]
                    assert top in sys.stdlib_module_names, f"{name} imports non-stdlib module: {top}"
        assert "psycopg" not in source
        assert "DATABASE_URL" not in source


def test_bulk_reclassify_preserves_user_classified_rows_and_records_snapshots(
    isolated_pg_db: IsolatedDatabase,
    tmp_path: Path,
) -> None:
    apply_migrations(
        isolated_pg_db.admin_dsn,
        ro_role=isolated_pg_db.ro_role,
        ro_password=isolated_pg_db.ro_password,
    )
    ids = _seed_sample_ledger(isolated_pg_db.admin_dsn)

    # Mark e1 as user-classified, leave e2 as pattern-classified
    with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
        with conn.transaction():
            conn.execute(
                """
                UPDATE ledger_entries
                SET category = 'work/travel', classified_by = 'user'
                WHERE entry_id = %s
                """,
                (ids["e1"],),
            )

    sock_path = tmp_path / "run_sock" / "tool.sock"
    with HostToolServer(
        socket_path=sock_path,
        admin_dsn=isolated_pg_db.admin_dsn,
        ro_dsn=isolated_pg_db.ro_dsn,
        run_id="run_bulk_guard",
    ) as server:
        # Bulk-reclassify across acc_cc without --overwrite-user
        res = _run_tool(
            "ledger_mutate.py",
            [
                "bulk-reclassify",
                "--account-id",
                "acc_cc",
                "--category",
                "misc/reviewed",
                "--pattern-ref",
                "cc-sweep",
                "--reason",
                "Pattern sweep on Visa",
            ],
            socket_path=sock_path,
        )
        assert res.returncode == 0, res.stderr
        intents = server.drain_staged_intents()

        with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
            with conn.transaction():
                applied = apply_write_intents(conn, intents, run_id="run_bulk_guard")

        assert applied[0]["affected_rows"] >= 1
        assert ids["e1"] not in applied[0]["entry_ids"]
        assert ids["e2"] in applied[0]["entry_ids"]

        with psycopg.connect(isolated_pg_db.admin_dsn) as conn:
            # e1 preserved as user-classified
            e1_cat, e1_by = conn.execute(
                "SELECT category, classified_by FROM ledger_entries WHERE entry_id = %s",
                (ids["e1"],),
            ).fetchone()
            assert (e1_cat, e1_by) == ("work/travel", "user")

            # Audit log for e2 captured before_snapshot & after_snapshot
            before_snap, after_snap = conn.execute(
                """
                SELECT before_snapshot, after_snapshot
                FROM ledger_audit_log
                WHERE run_id = 'run_bulk_guard' AND entry_id = %s
                """,
                (ids["e2"],),
            ).fetchone()
            assert before_snap["category"] == "entertainment/streaming"
            assert before_snap["pattern_ref"] == "netflix-streaming"
            assert after_snap["category"] == "misc/reviewed"
            assert after_snap["pattern_ref"] == "cc-sweep"




