"""Shared fixtures. Tests run with NO network: any non-loopback socket connect fails unless
marked ``live``."""

from __future__ import annotations

import os
import socket

import pytest

from stlc.config import default_rules
from stlc.oracle import LoanState


@pytest.fixture(autouse=True)
def _isolated_environ():
    """Commands under test may load .env into os.environ; restore it after every test."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture(autouse=True)
def _ado_tracker(_isolated_environ, monkeypatch):
    """Tests written before D25 use Azure DevOps stories; Jira tests set TRACKER themselves."""
    monkeypatch.setenv("TRACKER", "ado")


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    if request.node.get_closest_marker("live"):
        return

    real_connect, real_create = socket.socket.connect, socket.create_connection

    def _loopback(address) -> bool:  # the in-process console server; never the network
        return isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1", "localhost")

    def guard_connect(sock, address, *args, **kwargs):
        if _loopback(address):
            return real_connect(sock, address, *args, **kwargs)
        raise RuntimeError("network access attempted in an offline test")

    def guard_create(address, *args, **kwargs):
        if _loopback(address):
            return real_create(address, *args, **kwargs)
        raise RuntimeError("network access attempted in an offline test")

    monkeypatch.setattr(socket.socket, "connect", guard_connect)
    monkeypatch.setattr(socket, "create_connection", guard_create)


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
