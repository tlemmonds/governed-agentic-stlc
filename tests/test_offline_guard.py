"""The suite must be provably offline: the autouse guard blocks any socket connect."""

import pytest

from stlc.brd.fetch import fetch_brd


def test_network_is_blocked_in_offline_tests():
    with pytest.raises(Exception, match="network access attempted"):
        fetch_brd("https://everdemo.onrender.com/brd.html", timeout=2)
