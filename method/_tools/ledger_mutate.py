#!/usr/bin/env python3
"""Stdlib-only CLI tool for staging ledger write-intents over HTTP-over-UDS.

Mutations are buffered as staged DB write-intents on the host UDS server and
are NOT committed until the host commit gate succeeds.

Subcommands:
  annotate, flag, unflag, classify, bulk-reclassify, link-hold,
  pair-transfer, unpair-transfer, open-inquiry, resolve-inquiry,
  rollback-pattern
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys

DEFAULT_SOCKET_PATH = "/run/finance-tools/tool.sock"


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def resolve_socket_path(explicit: str | None) -> str:
    if explicit:
        return explicit
    return (
        os.environ.get("FINANCE_TOOL_SOCKET")
        or os.environ.get("FINANCE_UDS_SOCK")
        or DEFAULT_SOCKET_PATH
    )


def call_host_post(socket_path: str, path: str, payload: dict) -> dict:
    conn = UnixHTTPConnection(socket_path)
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
    except OSError as exc:
        print(json.dumps({"error": f"UDS connection failed: {exc}"}), file=sys.stderr)
        sys.exit(2)
    finally:
        conn.close()

    data = json.loads(raw) if raw else {}
    if resp.status >= 400:
        print(
            json.dumps({"status": resp.status, "error": data.get("error", data)}),
            file=sys.stderr,
        )
        sys.exit(1)
    return data


def _add_audit_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--reason", required=True, help="Audit reason (required)")
    p.add_argument("--pattern-ref", default=None, help="Optional Recognition Pattern slug")
    p.add_argument("--run-id", default=None, help="Optional host run ID override")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Stage ledger write-intents over HTTP-over-UDS"
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Path to host UDS socket (defaults to FINANCE_TOOL_SOCKET or /run/finance-tools/tool.sock)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ann = sub.add_parser("annotate", help="Stage an append-only Annotation")
    p_ann.add_argument("--entry-id", required=True)
    p_ann.add_argument("--body", required=True)
    p_ann.add_argument("--created-by", default="user")
    _add_audit_args(p_ann)

    p_flag = sub.add_parser("flag", help="Stage an active Flag on an entry")
    p_flag.add_argument("--entry-id", required=True)
    p_flag.add_argument("--flag-type", required=True)
    _add_audit_args(p_flag)

    p_unflag = sub.add_parser("unflag", help="Stage resolving an active Flag")
    p_unflag.add_argument("--flag-id", default=None)
    p_unflag.add_argument("--entry-id", default=None)
    p_unflag.add_argument("--flag-type", default=None)
    p_unflag.add_argument("--resolution", default=None)
    _add_audit_args(p_unflag)

    p_cls = sub.add_parser("classify", help="Stage active classification on an entry")
    p_cls.add_argument("--entry-id", required=True)
    p_cls.add_argument("--category", required=True)
    p_cls.add_argument("--merchant-display", default=None)
    p_cls.add_argument("--classified-by", default="user", choices=["plaid", "pattern", "user"])
    _add_audit_args(p_cls)

    p_bulk = sub.add_parser("bulk-reclassify", help="Stage bulk reclassification")
    p_bulk.add_argument("--category", required=True)
    p_bulk.add_argument("--merchant-display", default=None)
    p_bulk.add_argument("--classified-by", default="pattern", choices=["plaid", "pattern", "user"])
    p_bulk.add_argument("--entry-ids", default=None, help="Comma-separated entry UUIDs")
    p_bulk.add_argument("--match-text", default=None)
    p_bulk.add_argument("--account-id", default=None)
    p_bulk.add_argument("--current-category", default=None)
    p_bulk.add_argument("--overwrite-user", action="store_true", default=False)
    _add_audit_args(p_bulk)

    p_hold = sub.add_parser("link-hold", help="Stage Pending Hold -> Posted Transaction link")
    p_hold.add_argument("--hold-entry-id", required=True)
    p_hold.add_argument("--posted-entry-id", required=True)
    _add_audit_args(p_hold)

    p_pair = sub.add_parser("pair-transfer", help="Stage Internal Transfer pairing")
    p_pair.add_argument("--out-entry-id", required=True)
    p_pair.add_argument("--in-entry-id", required=True)
    p_pair.add_argument(
        "--match-method",
        default="manual",
        choices=["mask_and_auth", "mask_only", "auth_datetime", "fuzzy_window", "manual"],
    )
    p_pair.add_argument(
        "--status",
        default="confirmed",
        choices=["auto_matched", "confirmed", "rejected"],
    )
    p_pair.add_argument("--decided-by", default="user")
    _add_audit_args(p_pair)

    p_unpair = sub.add_parser("unpair-transfer", help="Stage Internal Transfer rejection")
    p_unpair.add_argument("--transfer-id", required=True)
    p_unpair.add_argument("--decided-by", default="user")
    _add_audit_args(p_unpair)

    p_open_inq = sub.add_parser("open-inquiry", help="Stage opening an Inquiry")
    p_open_inq.add_argument("--entry-id", default=None)
    p_open_inq.add_argument("--transfer-id", default=None)
    p_open_inq.add_argument("--kind", required=True)
    _add_audit_args(p_open_inq)

    p_res_inq = sub.add_parser("resolve-inquiry", help="Stage resolving/dismissing an Inquiry")
    p_res_inq.add_argument("--inquiry-id", required=True)
    p_res_inq.add_argument("--status", default="resolved", choices=["resolved", "dismissed"])
    _add_audit_args(p_res_inq)

    p_rb = sub.add_parser(
        "rollback-pattern",
        help="Preview (--dry-run) or stage a transactional Recognition Pattern rollback",
    )
    p_rb.add_argument("--batch-id", default=None, help="Optional audit batch UUID to roll back")
    p_rb.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Preview affected rows and preserved manual overrides without staging a mutation",
    )
    _add_audit_args(p_rb)

    return parser


def main() -> None:
    args = build_parser().parse_args()
    sock = resolve_socket_path(args.socket)

    payload: dict[str, object] = {
        "reason": args.reason,
        "pattern_ref": args.pattern_ref,
        "run_id": args.run_id,
    }

    if args.cmd == "annotate":
        payload.update(
            {
                "entry_id": args.entry_id,
                "body": args.body,
                "created_by": args.created_by,
            }
        )
    elif args.cmd == "flag":
        payload.update({"entry_id": args.entry_id, "flag_type": args.flag_type})
    elif args.cmd == "unflag":
        payload.update(
            {
                "flag_id": args.flag_id,
                "entry_id": args.entry_id,
                "flag_type": args.flag_type,
                "resolution": args.resolution,
            }
        )
    elif args.cmd == "classify":
        payload.update(
            {
                "entry_id": args.entry_id,
                "category": args.category,
                "merchant_display": args.merchant_display,
                "classified_by": args.classified_by,
            }
        )
    elif args.cmd == "bulk-reclassify":
        entry_ids = (
            [x.strip() for x in args.entry_ids.split(",") if x.strip()]
            if args.entry_ids
            else []
        )
        payload.update(
            {
                "category": args.category,
                "merchant_display": args.merchant_display,
                "classified_by": args.classified_by,
                "entry_ids": entry_ids,
                "match_text": args.match_text,
                "account_id": args.account_id,
                "current_category": args.current_category,
                "overwrite_user": args.overwrite_user,
            }
        )
    elif args.cmd == "link-hold":
        payload.update(
            {
                "hold_entry_id": args.hold_entry_id,
                "posted_entry_id": args.posted_entry_id,
            }
        )
    elif args.cmd == "pair-transfer":
        payload.update(
            {
                "out_entry_id": args.out_entry_id,
                "in_entry_id": args.in_entry_id,
                "match_method": args.match_method,
                "status": args.status,
                "decided_by": args.decided_by,
            }
        )
    elif args.cmd == "unpair-transfer":
        payload.update(
            {
                "transfer_id": args.transfer_id,
                "decided_by": args.decided_by,
            }
        )
    elif args.cmd == "open-inquiry":
        payload.update(
            {
                "entry_id": args.entry_id,
                "transfer_id": args.transfer_id,
                "kind": args.kind,
            }
        )
    elif args.cmd == "resolve-inquiry":
        payload.update({"inquiry_id": args.inquiry_id, "status": args.status})
    elif args.cmd == "rollback-pattern":
        payload.update({"batch_id": args.batch_id, "dry_run": args.dry_run})
    else:
        raise ValueError(f"unsupported subcommand: {args.cmd}")

    res = call_host_post(sock, f"/ledger_mutate/{args.cmd}", payload)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
