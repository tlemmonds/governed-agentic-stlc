"""Shared fixtures. Tests run with NO network: any socket connect fails unless marked ``live``."""

from __future__ import annotations

import socket

import pytest

from stlc.config import default_rules
from stlc.oracle import LoanState


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    if request.node.get_closest_marker("live"):
        return

    def guard(*_args, **_kwargs):
        raise RuntimeError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket, "create_connection", guard)


def pytest_collection_modifyitems(config, items):
    if config.getoption("-m"):
        return
    skip = pytest.mark.skip(reason="live test; run with -m live")
    for item in items:
        if item.get_closest_marker("live"):
            item.add_marker(skip)


@pytest.fixture
def rules():
    return default_rules()


@pytest.fixture
def l2001() -> LoanState:
    """Seed loan L2001: balance 9,500.00, limit 12,000, APR 17.99, 12 months."""
    return LoanState(
        loan_id="L2001",
        current_balance="9500.00",
        credit_limit="12000.00",
        apr="17.99",
        term_months=12,
    )
