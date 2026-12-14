"""pytest tests/  -- quota logic, no LLM needed."""
import pytest
from quota import TokenQuota, QuotaExceeded


@pytest.fixture
def q(tmp_path):
    return TokenQuota(str(tmp_path / "t.db"), default_limit=1000)


def test_reserve_commit(q):
    rid = q.reserve("u", 300)
    assert q.usage("u")["reserved"] == 300
    q.commit(rid, 120)
    u = q.usage("u")
    assert (u["used"], u["reserved"], u["remaining"]) == (120, 0, 880)


def test_blocks_over_limit(q):
    q.commit(q.reserve("u", 900), 900)
    with pytest.raises(QuotaExceeded):
        q.reserve("u", 200)


def test_release_frees_tokens(q):
    rid = q.reserve("u", 1000)
    q.release(rid)
    assert q.usage("u")["remaining"] == 1000


def test_resets_next_day(q):
    q.commit(q.reserve("u", 1000), 1000)
    q.today = lambda: "2999-01-01"
    assert q.usage("u")["used"] == 0
    q.reserve("u", 500)  # allowed again


def test_per_user_limit(q):
    q.set_limit("vip", 5000)
    assert q.usage("vip")["limit"] == 5000
    assert q.usage("normal")["limit"] == 1000
