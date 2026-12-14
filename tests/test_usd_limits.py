"""$ limits: per user (plan + override), per team, daily + monthly, on every backend."""
import pytest

from conftest import make_gateway
from quotagw.quota import QuotaExceeded

# fake upstream: 20 prompt + 30 completion tokens; gpt-4o-mini priced 0.15 / 0.60 per 1M
CALL_COST = (20 * 0.15 + 30 * 0.60) / 1e6  # = 0.000021


def test_reserve_checks_usd(backend):
    _, gw = make_gateway(*backend, daily=0)
    q, s = gw.quota, gw.store
    s.create_user("u", "s", "h", "free")
    s.update_user("u", daily_usd=0.01)
    u = s.get_user("u")
    q.commit(q.reserve("u", u, 10, 0.006), 0, 10, 10, 0.006)
    r = q.reserve("u", u, 10, 0.003)  # 0.009 incl. reservation
    with pytest.raises(QuotaExceeded) as e:
        q.reserve("u", u, 10, 0.002)
    assert e.value.scope == "daily_usd" and "Daily $ limit" in str(e.value)
    q.commit(r, 0, 10, 10, 0.001)  # real cost lower than reserved
    us = q.usage("u")
    assert us["cost_today_usd"] == pytest.approx(0.007) and us["remaining_usd"] == pytest.approx(0.003)


def test_team_monthly_usd(backend):
    _, gw = make_gateway(*backend, daily=0)
    q, s = gw.quota, gw.store
    s.create_team("eng", monthly_usd=0.05)
    s.create_user("a", "s", "h", "free", team="eng")
    a = s.get_user("a")
    q.commit(q.reserve("a", a, 1, 0.04), 0, 1, 1, 0.04)
    with pytest.raises(QuotaExceeded) as e:
        q.reserve("a", a, 1, 0.02)
    assert e.value.scope == "team_monthly_usd"
    assert q.usage("a")["team"]["cost_month_usd"] == pytest.approx(0.04)


@pytest.mark.anyio
async def test_gateway_blocks_on_usd_and_caps_max_tokens(tmp_path):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/u.db", daily=0)
    gw.settings.plans["free"]["daily_usd"] = CALL_COST * 2.5
    gw.quota.plans = gw.settings.plans
    calls = 0
    with pytest.raises(QuotaExceeded) as e:
        for _ in range(10):
            await gw.chat("u", [{"role": "user", "content": "hi"}])
            calls += 1
    assert e.value.scope == "daily_usd" and calls in (2, 3)
    assert gw.quota.usage("u")["cost_today_usd"] <= CALL_COST * 3 + 1e-9


@pytest.mark.anyio
async def test_unpriced_model_ignores_usd_until_spent(tmp_path):
    s, gw = make_gateway(f"sqlite:///{tmp_path}/u.db", daily=0)
    gw.quota.plans["free"]["daily_usd"] = 0.001
    r = await gw.chat("u", [{"role": "user", "content": "hi"}], model="claude")  # no price -> $0
    assert r.cost_usd == 0 and gw.quota.usage("u")["remaining_usd"] == pytest.approx(0.001)


def test_admin_sets_usd_limits_and_429(tmp_path):
    from fastapi.testclient import TestClient
    from conftest import fake_client
    from quotagw.web import create_app
    s, gw = make_gateway(f"sqlite:///{tmp_path}/w.db", daily=0)
    c = TestClient(create_app(s, gw, fake_client()))
    c.post("/signup", data={"username": "mahi", "password": "password1"})
    c.post("/admin/users/mahi", data={"plan": "free", "daily_usd": "$0.00005", "is_admin": "on"})
    assert gw.store.get_user("mahi")["daily_usd"] == pytest.approx(0.00005)
    c.post("/admin/teams", data={"name": "eng", "monthly_usd": "12.5"})
    assert gw.store.get_team("eng")["monthly_usd"] == 12.5
    codes = [c.post("/api/chat", json={"message": "hi"}).status_code for _ in range(4)]
    assert codes[0] == 200 and 429 in codes
    j = c.post("/api/chat", json={"message": "hi"}).json()
    assert j["scope"] == "daily_usd" and "$" in j["message"]
    u = c.get("/api/usage").json()
    assert u["limit_usd"] == pytest.approx(0.00005) and u["remaining_usd"] is not None
    html = c.get("/admin").text
    assert 'name="daily_usd"' in html and "$/month" in html
