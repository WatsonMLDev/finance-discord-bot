#!/usr/bin/env python3
"""Stdlib-only CLI tool for guarded read-only ad-hoc SQL over HTTP-over-UDS.

Communicates exclusively with the host tool helper via a Unix domain socket.
Holds zero database credentials and requires zero third-party packages.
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


def call_host(
    socket_path: str,
    method: str,
    path: str,
    payload: dict | None = None,
) -> dict:
    conn = UnixHTTPConnection(socket_path)
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
    except OSError as exc:
        print(json.dumps({"error": f"UDS connection failed: {exc}"}), file=sys.stderr)
        sys.exit(2)
    finally:
        conn.close()

    data = json.loads(raw) if raw else {}
    if resp.status >= 400:
        print(json.dumps({"status": resp.status, "error": data.get("error", data)}), file=sys.stderr)
        sys.exit(1)
    return data


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Execute a read-only SQL query over HTTP-over-UDS"
    )
    parser.add_argument(
        "--socket",
        default=None,
        help="Path to host UDS socket (defaults to FINANCE_TOOL_SOCKET or /run/finance-tools/tool.sock)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=200,
        help="Maximum rows to return (default 200, max 1000)",
    )
    parser.add_argument(
        "--query",
        dest="query_flag",
        default=None,
        help="Read-only SQL query string (or '-' to read from stdin)",
    )
    parser.add_argument(
        "query",
        nargs="?",
        default=None,
        help="Read-only SQL query string (or '-' to read from stdin)",
    )

    args = parser.parse_args()
    raw_query = args.query_flag if args.query_flag is not None else args.query
    if raw_query is None:
        parser.error("a SQL query is required (pass as positional argument or via --query)")
    if args.query_flag is not None and args.query is not None:
        parser.error("specify the SQL query either positionally or via --query, not both")
    query = sys.stdin.read() if raw_query == "-" else raw_query
    sock = resolve_socket_path(args.socket)
    result = call_host(sock, "POST", "/sql_read", {"query": query, "limit": args.limit})
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
