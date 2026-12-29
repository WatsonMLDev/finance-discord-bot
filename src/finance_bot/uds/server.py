"""Host-side HTTP-over-Unix-Domain-Socket tool server."""

from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import socketserver
import threading
from typing import Any
from urllib.parse import parse_qs, urlparse

from finance_bot.uds.intents import (
    StagedIntentBuffer,
    WriteIntent,
    validate_and_build_intent,
)
from finance_bot.uds.queries import (
    SQL_READ_DEFAULT_LIMIT,
    execute_sql_read,
    query_accounts,
    query_audit_log,
    query_entries_list,
    query_entries_search,
    query_entry_get,
    query_flags,
    query_inquiries,
    query_transfers,
    query_unexplained,
)


def _first(qs: dict[str, list[str]], key: str) -> str | None:
    vals = qs.get(key)
    if not vals:
        return None
    return vals[0]


def _first_int(qs: dict[str, list[str]], key: str) -> int | None:
    val = _first(qs, key)
    if val is None or val == "":
        return None
    return int(val)


class ThreadingUnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class HostToolServer:
    """Host-side mediated HTTP-over-UDS server for sandboxed CLI tools."""

    def __init__(
        self,
        *,
        socket_path: Path | str,
        admin_dsn: str,
        ro_dsn: str,
        run_id: str | None = None,
        vault_dir: Path | str | None = None,
    ) -> None:
        self.socket_path = Path(socket_path)
        self.admin_dsn = admin_dsn
        self.ro_dsn = ro_dsn
        self.run_id = run_id
        self.vault_dir = Path(vault_dir) if vault_dir is not None else None
        self._intent_buffer = StagedIntentBuffer()
        self._server: ThreadingUnixHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def staged_intents(self) -> list[WriteIntent]:
        """Return a snapshot of currently staged write-intents."""
        return self._intent_buffer.snapshot()

    def drain_staged_intents(self) -> list[WriteIntent]:
        """Atomically return and clear staged write-intents (for commit gate)."""
        return self._intent_buffer.drain()

    def clear_staged_intents(self) -> None:
        """Discard all staged write-intents (e.g., on Tier 3 conflict)."""
        self._intent_buffer.clear()

    def _dispatch_query(self, op: str, qs: dict[str, list[str]]) -> dict[str, Any]:
        if op == "accounts":
            return query_accounts(
                self.ro_dsn,
                item_id=_first(qs, "item_id"),
                account_type=_first(qs, "type"),
            )
        if op == "list":
            return query_entries_list(
                self.ro_dsn,
                account_id=_first(qs, "account_id"),
                status=_first(qs, "status"),
                category=_first(qs, "category"),
                since=_first(qs, "since"),
                until=_first(qs, "until"),
                pattern_ref=_first(qs, "pattern_ref"),
                limit=_first_int(qs, "limit"),
                offset=_first_int(qs, "offset") or 0,
            )
        if op == "get":
            return query_entry_get(
                self.ro_dsn,
                entry_id=_first(qs, "entry_id") or "",
            )
        if op == "search":
            return query_entries_search(
                self.ro_dsn,
                query=_first(qs, "query") or "",
                limit=_first_int(qs, "limit"),
            )
        if op == "unexplained":
            return query_unexplained(
                self.ro_dsn,
                status=_first(qs, "status"),
                limit=_first_int(qs, "limit"),
            )
        if op == "transfers":
            return query_transfers(
                self.ro_dsn,
                status=_first(qs, "status"),
                limit=_first_int(qs, "limit"),
            )
        if op == "flags":
            return query_flags(
                self.ro_dsn,
                status=_first(qs, "status"),
                flag_type=_first(qs, "flag_type"),
                entry_id=_first(qs, "entry_id"),
                limit=_first_int(qs, "limit"),
            )
        if op == "inquiries":
            return query_inquiries(
                self.ro_dsn,
                status=_first(qs, "status"),
                kind=_first(qs, "kind"),
                entry_id=_first(qs, "entry_id"),
                limit=_first_int(qs, "limit"),
            )
        if op == "audit":
            return query_audit_log(
                self.ro_dsn,
                entry_id=_first(qs, "entry_id"),
                pattern_ref=_first(qs, "pattern_ref"),
                batch_id=_first(qs, "batch_id"),
                run_id=_first(qs, "run_id"),
                limit=_first_int(qs, "limit"),
            )
        raise KeyError(op)

    def _build_handler(self) -> type[http.server.BaseHTTPRequestHandler]:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def address_string(self) -> str:
                return "uds-client"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, status: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_json_body(self) -> dict[str, Any]:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0:
                    return {}
                raw = self.rfile.read(length).decode("utf-8")
                data = json.loads(raw)
                if not isinstance(data, dict):
                    raise ValueError("JSON body must be an object")
                return data

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                if parsed.path == "/health":
                    self._send_json(200, {"ok": True})
                    return
                if parsed.path.startswith("/ledger_query/"):
                    op = parsed.path.removeprefix("/ledger_query/")
                    try:
                        res = outer._dispatch_query(op, qs)
                        self._send_json(200, res)
                    except KeyError:
                        self._send_json(404, {"error": f"unknown ledger_query op: {op}"})
                    except LookupError as exc:
                        self._send_json(404, {"error": str(exc)})
                    except ValueError as exc:
                        self._send_json(400, {"error": str(exc)})
                    except Exception as exc:
                        self._send_json(400, {"error": str(exc)})
                    return
                self._send_json(404, {"error": f"unknown endpoint: {parsed.path}"})

            def do_POST(self) -> None:
                parsed = urlparse(self.path)
                try:
                    payload = self._read_json_body()
                except Exception as exc:
                    self._send_json(400, {"error": f"invalid JSON payload: {exc}"})
                    return

                try:
                    if parsed.path == "/sql_read":
                        query = str(payload.get("query", ""))
                        limit = int(payload.get("limit", SQL_READ_DEFAULT_LIMIT))
                        res = execute_sql_read(outer.ro_dsn, query, limit=limit)
                        self._send_json(200, res)
                        return
                    if parsed.path.startswith("/ledger_mutate/"):
                        action = parsed.path.removeprefix("/ledger_mutate/")
                        if action == "rollback-pattern" and payload.get("dry_run"):
                            from finance_bot.patterns.rollback import (
                                preview_rollback_pattern,
                            )

                            preview = preview_rollback_pattern(
                                outer.ro_dsn,
                                pattern_ref=(payload.get("pattern_ref") or "").strip() or None,
                                batch_id=(payload.get("batch_id") or "").strip() or None,
                                vault_root=outer.vault_dir,
                            )
                            self._send_json(200, preview)
                            return
                        intent = validate_and_build_intent(
                            action,
                            payload,
                            default_run_id=outer.run_id,
                        )
                        pending_count = outer._intent_buffer.append(intent)
                        self._send_json(
                            200,
                            {
                                "staged": True,
                                **intent.to_dict(),
                                "pending_count": pending_count,
                            },
                        )
                        return
                    self._send_json(404, {"error": f"unknown endpoint: {parsed.path}"})
                except KeyError as exc:
                    self._send_json(404, {"error": f"unknown ledger_mutate action: {exc}"})
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"error": str(exc)})

        return Handler

    def start(self) -> None:
        if self._server is not None:
            return
        parent = self.socket_path.parent
        parent.mkdir(parents=True, exist_ok=True)
        os.chmod(parent, 0o700)
        if self.socket_path.exists():
            self.socket_path.unlink()

        self._server = ThreadingUnixHTTPServer(
            str(self.socket_path),
            self._build_handler(),
        )
        os.chmod(self.socket_path, 0o666)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="finance-uds-tool-server",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self.socket_path.exists():
            self.socket_path.unlink()

    def __enter__(self) -> HostToolServer:
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()
