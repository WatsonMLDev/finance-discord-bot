#!/usr/bin/env python3
"""Thin stdlib-only CLI tool inside Method (`method/_tools/ledger.py`).

Communicates exclusively with the host helper over HTTP-over-Unix-Domain-Socket.
Holds zero database credentials and requires zero outbound network access.
"""

import argparse
import http.client
import json
import os
import socket
import sys


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 5.0):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.socket_path)


def call_host(method: str, path: str, payload: dict | None = None) -> dict:
    sock_path = os.environ.get("FINANCE_UDS_SOCK")
    if not sock_path:
        print(json.dumps({"error": "FINANCE_UDS_SOCK not set"}), file=sys.stderr)
        sys.exit(2)
    conn = UnixHTTPConnection(sock_path)
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    conn.request(method, path, body=body, headers=headers)
    resp = conn.getresponse()
    raw = resp.read().decode("utf-8")
    data = json.loads(raw) if raw else {}
    if resp.status >= 400:
        print(json.dumps({"status": resp.status, "error": data}), file=sys.stderr)
        sys.exit(1)
    return data


def main() -> None:
    parser = argparse.ArgumentParser(description="Mediated ledger CLI (HTTP-over-UDS)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list-txns")

    p_ann = sub.add_parser("annotate")
    p_ann.add_argument("--txn-id", required=True)
    p_ann.add_argument("--category", required=True)
    p_ann.add_argument("--note", required=True)
    p_ann.add_argument("--run-id", default="unknown")

    p_bulk = sub.add_parser("bulk-reclassify")
    p_bulk.add_argument("--merchant", required=True)
    p_bulk.add_argument("--category", required=True)
    p_bulk.add_argument("--run-id", default="unknown")

    p_sql = sub.add_parser("sql")
    p_sql.add_argument("query")

    args = parser.parse_args()
    if args.cmd == "list-txns":
        res = call_host("GET", "/ops/list-txns")
    elif args.cmd == "annotate":
        res = call_host(
            "POST",
            "/ops/annotate",
            {
                "txn_id": args.txn_id,
                "category": args.category,
                "note": args.note,
                "run_id": args.run_id,
            },
        )
    elif args.cmd == "bulk-reclassify":
        res = call_host(
            "POST",
            "/ops/bulk-reclassify",
            {
                "merchant": args.merchant,
                "category": args.category,
                "run_id": args.run_id,
            },
        )
    elif args.cmd == "sql":
        res = call_host("POST", "/ops/sql", {"query": args.query})
    else:
        raise ValueError(args.cmd)

    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
