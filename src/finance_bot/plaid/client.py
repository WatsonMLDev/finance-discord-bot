"""Plaid API client adapter protocol, HTTP implementation, and deterministic fake."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any, Protocol


PLAID_ENV_BASE_URLS: dict[str, str] = {
    "sandbox": "https://sandbox.plaid.com",
    "development": "https://development.plaid.com",
    "production": "https://production.plaid.com",
}


class PlaidApiError(RuntimeError):
    """Raised when a Plaid API request fails."""

    def __init__(self, message: str, *, status_code: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class PlaidClient(Protocol):
    """Host-side Plaid REST API seam."""

    def accounts_get(self, access_token: str) -> dict[str, Any]:
        """Call POST /accounts/get and return the parsed JSON payload."""
        ...

    def transactions_sync(
        self,
        access_token: str,
        *,
        cursor: str | None = None,
        count: int = 500,
        include_original_description: bool = True,
    ) -> dict[str, Any]:
        """Call POST /transactions/sync and return the parsed JSON payload."""
        ...


class HttpPlaidClient:
    """Stdlib urllib-based Plaid REST API client for host-side ingestion."""

    def __init__(
        self,
        *,
        client_id: str,
        secret: str,
        env: str = "production",
        base_url: str | None = None,
        timeout_seconds: float = 30.0,
    ) -> None:
        if base_url is not None:
            self._base_url = base_url.rstrip("/")
        else:
            if env not in PLAID_ENV_BASE_URLS:
                raise ValueError(f"Unsupported Plaid env: {env!r}")
            self._base_url = PLAID_ENV_BASE_URLS[env]
        self._client_id = client_id
        self._secret = secret
        self._timeout = timeout_seconds

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = {
            "client_id": self._client_id,
            "secret": self._secret,
            **payload,
        }
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace")
            raise PlaidApiError(
                f"Plaid {path} failed with HTTP {exc.code}: {err_body}",
                status_code=exc.code,
                body=err_body,
            ) from exc
        except urllib.error.URLError as exc:
            raise PlaidApiError(f"Plaid {path} network error: {exc.reason}") from exc

    def accounts_get(self, access_token: str) -> dict[str, Any]:
        return self._post("/accounts/get", {"access_token": access_token})

    def transactions_sync(
        self,
        access_token: str,
        *,
        cursor: str | None = None,
        count: int = 500,
        include_original_description: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "access_token": access_token,
            "count": count,
            "options": {
                "include_original_description": include_original_description,
            },
        }
        if cursor is not None:
            payload["cursor"] = cursor
        return self._post("/transactions/sync", payload)


class FakePlaidClient:
    """Deterministic in-memory Plaid client for integration tests."""

    def __init__(
        self,
        *,
        accounts_response: dict[str, Any],
        sync_pages: list[dict[str, Any] | Exception],
    ) -> None:
        self._accounts_response = accounts_response
        self._sync_pages = list(sync_pages)
        self._page_index = 0
        self.call_order: list[str] = []
        self.accounts_get_calls: list[dict[str, Any]] = []
        self.transactions_sync_calls: list[dict[str, Any]] = []

    def accounts_get(self, access_token: str) -> dict[str, Any]:
        self.call_order.append("accounts_get")
        self.accounts_get_calls.append({"access_token": access_token})
        return self._accounts_response

    def transactions_sync(
        self,
        access_token: str,
        *,
        cursor: str | None = None,
        count: int = 500,
        include_original_description: bool = True,
    ) -> dict[str, Any]:
        self.call_order.append("transactions_sync")
        self.transactions_sync_calls.append(
            {
                "access_token": access_token,
                "cursor": cursor,
                "count": count,
                "include_original_description": include_original_description,
            }
        )
        if self._page_index >= len(self._sync_pages):
            return {
                "added": [],
                "modified": [],
                "removed": [],
                "next_cursor": cursor or "",
                "has_more": False,
            }
        page = self._sync_pages[self._page_index]
        self._page_index += 1
        if isinstance(page, Exception):
            raise page
        return page
