"""Quota behaviour on every backend: SQLite, DuckDB, SQLite+Redis (and Postgres if TEST_POSTGRES_URL is set)."""
import pytest

from conftest import make_gateway
from quotagw.quota import QuotaExceeded


def test_reserve_commit_release(backend):
    _, gw = make_gateway(*backend, daily=1000)
    q = gw.quota
    gw.store.create_user("u", "s", "h", "free")
    u = gw.store.get_user("u")
    r = q.reserve("u", u, 300)
    assert q.usage("u")["reserved"] == 300
    q.commit(r, 50, 70, 120, 0.01)
    us = q.usage("u")
    assert (us["used"], us["reserved"], us["remaining"]) == (120, 0, 880)
    r2 = q.reserve("u", u, 500)
    q.release(r2)
    assert q.usage("u")["remaining"] == 880


def test_daily_block_and_next_day_reset(backend):
    _, gw = make_gateway(*backend, daily=1000)
    q = gw.quota
    gw.store.create_user("u", "s", "h", "free")
    q.commit(q.reserve("u", None, 900), 0, 900, 900)
    with pytest.raises(QuotaExceeded) as e:
        q.reserve("u", None, 200)
    assert e.value.scope == "daily"
    q.today = lambda: "2999-01-01"
    assert q.usage("u")["used"] == 0
    q.reserve("u", None, 500)


def test_monthly_limit(backend):
    _, gw = make_gateway(*backend, daily=0, monthly=1000)
    q = gw.quota
    q.commit(q.reserve("u", None, 950), 0, 950, 950)
    with pytest.raises(QuotaExceeded) as e:
        q.reserve("u", None, 100)
    assert e.value.scope == "monthly"


def test_plan_and_override(backend):
    _, gw = make_gateway(*backend, daily=1000)
    gw.store.create_user("u", "s", "h", "free")
    assert gw.quota.usage("u")["limit"] == 1000
    gw.store.update_user("u", plan="pro")
    assert gw.quota.usage("u")["remaining"] is None  # unlimited
    gw.store.update_user("u", daily_limit=5)
    assert gw.quota.usage("u")["limit"] == 5


def test_admin_reset_today(backend):
    _, gw = make_gateway(*backend, daily=1000)
    q = gw.quota
    q.commit(q.reserve("u", None, 900), 0, 900, 900)
    q.reset_today("u")
    assert q.usage("u")["used"] == 0
