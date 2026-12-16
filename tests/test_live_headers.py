"""Regression checks for public live adapters. These tests make no network requests."""
from backend.live_sources import ADAPTERS


def test_adapters_do_not_supply_fixed_login_or_session_headers():
    for name in ("bilibili", "douyin"):
        adapter = ADAPTERS[name](cookies="")
        assert not adapter.pc_headers.get("cookie")
        assert not adapter.mobile_headers.get("cookie")
        supplied = ADAPTERS[name](cookies="example=fixture")
        assert supplied.pc_headers["cookie"] == "example=fixture"

    headers = ADAPTERS["xhs"](cookies="").mobile_headers
    assert "sid=" not in headers["xy-common-params"].lower()
