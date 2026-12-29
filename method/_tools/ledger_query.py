#!/usr/bin/env python3
"""Stdlib-only CLI tool for routine ledger reads over HTTP-over-UDS.

Subcommands:
  accounts, list, get, search, unexplained, transfers, flags, inquiries, audit
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import sys
import urllib.parse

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


def call_host_get(socket_path: str, path: str, params: dict[str, object]) -> dict:
    filtered = {k: str(v) for k, v in params.items() if v is not None}
    full_path = f"{path}?{urllib.parse.urlencode(filtered)}" if filtered else path
    conn = UnixHTTPConnection(socket_path)
    try:
        conn.request("GET", full_path)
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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Query ledger state over HTTP-over-UDS"
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Path to host UDS socket (defaults to FINANCE_TOOL_SOCKET or /run/finance-tools/tool.sock)",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_acc = sub.add_parser("accounts", help="List Linked Accounts")
    p_acc.add_argument("--item-id", default=None)
    p_acc.add_argument("--type", dest="account_type", default=None)

    p_list = sub.add_parser("list", help="List Ledger Entries")
    p_list.add_argument("--account-id", default=None)
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--category", default=None)
    p_list.add_argument("--since", default=None)
    p_list.add_argument("--until", default=None)
    p_list.add_argument("--pattern-ref", default=None)
    p_list.add_argument("--limit", type=int, default=None)
    p_list.add_argument("--offset", type=int, default=0)

    p_get = sub.add_parser("get", help="Get one Ledger Entry with full context")
    p_get.add_argument("--entry-id", dest="entry_id_flag", default=None)
    p_get.add_argument("entry_id_pos", nargs="?", default=None)

    p_search = sub.add_parser("search", help="Search entries by description/merchant text")
    p_search.add_argument("query_pos", nargs="?", default=None)
    p_search.add_argument("--query", dest="query_flag", default=None)
    p_search.add_argument("--limit", type=int, default=None)

    p_unexp = sub.add_parser("unexplained", help="List uncategorized or open-inquiry entries")
    p_unexp.add_argument("--status", default=None)
    p_unexp.add_argument("--limit", type=int, default=None)

    p_xfer = sub.add_parser("transfers", help="List Internal Transfers")
    p_xfer.add_argument("--status", default=None)
    p_xfer.add_argument("--limit", type=int, default=None)

    p_flags = sub.add_parser("flags", help="List Flags")
    p_flags.add_argument("--status", default=None)
    p_flags.add_argument("--flag-type", default=None)
    p_flags.add_argument("--entry-id", default=None)
    p_flags.add_argument("--limit", type=int, default=None)

    p_inq = sub.add_parser("inquiries", help="List Inquiries")
    p_inq.add_argument("--status", default=None)
    p_inq.add_argument("--kind", default=None)
    p_inq.add_argument("--entry-id", default=None)
    p_inq.add_argument("--limit", type=int, default=None)

    p_audit = sub.add_parser("audit", help="List Ledger Audit Log rows")
    p_audit.add_argument("--entry-id", default=None)
    p_audit.add_argument("--pattern-ref", default=None)
    p_audit.add_argument("--batch-id", default=None)
    p_audit.add_argument("--run-id", default=None)
    p_audit.add_argument("--limit", type=int, default=None)

    return parser


def main() -> None:
    args = build_parser().parse_args()
    sock = resolve_socket_path(args.socket)

    if args.cmd == "accounts":
        params = {"item_id": args.item_id, "type": args.account_type}
    elif args.cmd == "list":
        params = {
            "account_id": args.account_id,
            "status": args.status,
            "category": args.category,
            "since": args.since,
            "until": args.until,
            "pattern_ref": args.pattern_ref,
            "limit": args.limit,
            "offset": args.offset,
        }
    elif args.cmd == "get":
        entry_id = args.entry_id_flag or args.entry_id_pos
        if not entry_id:
            print(json.dumps({"error": "entry_id is required"}), file=sys.stderr)
            sys.exit(2)
        params = {"entry_id": entry_id}
    elif args.cmd == "search":
        query = args.query_flag or args.query_pos
        if not query:
            print(json.dumps({"error": "search query is required"}), file=sys.stderr)
            sys.exit(2)
        params = {"query": query, "limit": args.limit}
    elif args.cmd == "unexplained":
        params = {"status": args.status, "limit": args.limit}
    elif args.cmd == "transfers":
        params = {"status": args.status, "limit": args.limit}
    elif args.cmd == "flags":
        params = {
            "status": args.status,
            "flag_type": args.flag_type,
            "entry_id": args.entry_id,
            "limit": args.limit,
        }
    elif args.cmd == "inquiries":
        params = {
            "status": args.status,
            "kind": args.kind,
            "entry_id": args.entry_id,
            "limit": args.limit,
        }
    elif args.cmd == "audit":
        params = {
            "entry_id": args.entry_id,
            "pattern_ref": args.pattern_ref,
            "batch_id": args.batch_id,
            "run_id": args.run_id,
            "limit": args.limit,
        }
    else:
        raise ValueError(f"unsupported subcommand: {args.cmd}")

    res = call_host_get(sock, f"/ledger_query/{args.cmd}", params)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
