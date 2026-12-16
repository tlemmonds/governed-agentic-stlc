"""HTTP client for the AUT's PRODUCT and test-data endpoints (origination, servicing, reset).

Deliberately has NO bug-control methods: the bug-injection admin API is reachable only
from ``stlc.demo`` (enforced by tests/test_isolation.py).
"""

from __future__ import annotations

import os
import time
from typing import Any

import httpx

DEFAULT_TIMEOUT = 30.0


def aut_base_url() -> str:
    """``AUT_BASE_URL`` from the environment; never hardcoded in code."""
    url = os.environ.get("AUT_BASE_URL", "").rstrip("/")
    if not url:
        raise RuntimeError("AUT_BASE_URL is not set (see .env.example)")
    return url


class AutError(RuntimeError):
    pass


class AutClient:
    def __init__(self, base_url: str, transport: httpx.BaseTransport | None = None):
        self.base_url = base_url.rstrip("/")
        self.http = httpx.Client(
            base_url=self.base_url,
            timeout=DEFAULT_TIMEOUT,
            # Retries a connection that could not be opened, never a request that was sent.
            transport=transport or httpx.HTTPTransport(retries=3),
        )

    def close(self) -> None:
        self.http.close()

    def _json(self, method: str, path: str, body: Any = None) -> tuple[int, Any]:
        resp = self.http.request(method, path, json=body)
        try:
            data = resp.json()
        except ValueError:
            data = resp.text
        return resp.status_code, data

    # --- hygiene -------------------------------------------------------------------------------

    def warm_up(self, attempts: int = 8, first_delay: float = 2.0) -> float:
        """Health ping with exponential backoff (Render instances cold-start). Returns seconds."""
        started, delay = time.time(), first_delay
        for i in range(attempts):
            try:
                resp = self.http.get("/health", timeout=60)
                if resp.status_code == 200:
                    return round(time.time() - started, 2)
            except httpx.HTTPError:
                pass
            if i < attempts - 1:
                time.sleep(delay)
                delay = min(delay * 2, 30)
        raise AutError(f"AUT not healthy after {attempts} attempts: {self.base_url}")

    def reset(self) -> None:
        """Restore golden seed data (FR-A3)."""
        status, data = self._json("POST", "/api/admin/reset")
        if status != 200:
            raise AutError(f"reset failed: {status} {data}")

    # --- origination ---------------------------------------------------------------------------

    def create_application(self, fields: dict[str, Any]) -> str:
        status, data = self._json("POST", "/api/applications", fields)
        if status != 201:
            raise AutError(f"create application failed: {status} {data}")
        return data["guid"]

    def submit(self, guid: str) -> dict[str, Any]:
        status, data = self._json("POST", f"/api/applications/{guid}/submit")
        if status != 200:
            raise AutError(f"submit failed: {status} {data}")
        return data

    def get_application(self, guid: str) -> dict[str, Any]:
        status, data = self._json("GET", f"/api/applications/{guid}")
        if status != 200:
            raise AutError(f"get application failed: {status} {data}")
        return data

    def plaid_link(self, guid: str, user: str = "user_good", password: str = "pass_good") -> dict:
        """Plaid SANDBOX bank verification (synthetic sandbox credentials from the BRD)."""
        _, data = self._json(
            "POST",
            "/plaid/sandbox/link",
            {"guid": guid, "plaidUser": user, "plaidPassword": password},
        )
        return data

    # --- servicing -----------------------------------------------------------------------------

    def reset_loan(self, loan_id: str) -> None:
        status, data = self._json("POST", f"/api/admin/loans/{loan_id}/reset")
        if status != 200:
            raise AutError(f"loan reset failed: {status} {data}")

    def set_balance(self, loan_id: str, balance: str) -> None:
        status, data = self._json(
            "PATCH", f"/api/admin/loans/{loan_id}", {"currentBalance": float(balance)}
        )
        if status != 200:
            raise AutError(f"loan patch failed: {status} {data}")

    def get_loan(self, loan_id: str) -> dict[str, Any]:
        status, data = self._json("GET", f"/api/loans/{loan_id}")
        if status != 200:
            raise AutError(f"get loan failed: {status} {data}")
        return data

    def cash_advance(self, loan_id: str, amount: str) -> tuple[int, Any]:
        return self._json("POST", f"/api/loans/{loan_id}/cash-advance", {"amount": float(amount)})

    def age_last_advance(self, loan_id: str, days: int) -> None:
        """Test-only control (EVER-30): move the loan's last advance back ``days`` days."""
        status, data = self._json(
            "POST", f"/api/admin/loans/{loan_id}/last-advance", {"daysAgo": days}
        )
        if status != 200:
            raise AutError(f"moving the last advance back failed: {status} {data}")

    def payment(self, loan_id: str, amount: str) -> tuple[int, Any]:
        return self._json("POST", f"/api/loans/{loan_id}/payment", {"amount": float(amount)})
