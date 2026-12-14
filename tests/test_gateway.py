import pytest

from conftest import make_gateway
from quotagw.gateway import GuardrailViolation, QuotaExceeded, trim_history
from quotagw.guardrails import mask_pii


@pytest.mark.anyio
async def test_fallback_usage_cost_and_logs(tmp_path):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/g.db")
    r = await gw.chat("u", [{"role": "user", "content": "hi"}])
    assert r.text == "Hello world" and r.deployment == "openai/gpt-4o-mini"  # skipped the 503 host
    assert (r.prompt_tokens, r.completion_tokens, r.total_tokens) == (20, 30, 50) and r.usage_exact
    assert r.cost_usd == pytest.approx((20 * 0.15 + 30 * 0.60) / 1e6)
    assert gw.router.deployments[0].cooldown_until > 0  # failing deployment is cooling down
    assert gw.store.model_stats("2000-01-01")[0][1] == 1


@pytest.mark.anyio
async def test_anthropic_native(tmp_path):
    _, gw = make_gateway(f"duckdb:///{tmp_path}/g.duckdb")
    r = await gw.chat("u", [{"role": "system", "content": "be nice"}, {"role": "user", "content": "hi"}], model="claude")
    assert r.text == "Hi from claude" and r.total_tokens == 16


@pytest.mark.anyio
async def test_blocks_when_exhausted(tmp_path):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/g.db", daily=200)
    with pytest.raises(QuotaExceeded):
        for _ in range(10):
            await gw.chat("u", [{"role": "user", "content": "hi"}])
    assert gw.quota.usage("u")["used"] <= 250


@pytest.mark.anyio
async def test_guardrails(tmp_path):
    _, gw = make_gateway(f"sqlite:///{tmp_path}/g.db", guardrails={"blocked_terms": ["secret-project"]})
    with pytest.raises(GuardrailViolation):
        await gw.chat("u", [{"role": "user", "content": "tell me about SECRET-PROJECT"}])


def test_mask_pii():
    out = mask_pii("mail a@b.com, call +91 9876543210, PAN ABCDE1234F, aadhaar 2345 6789 0123, card 4111 1111 1111 1111")
    for tag in ("[EMAIL]", "[PHONE]", "[PAN]", "[AADHAAR]", "[CARD]"):
        assert tag in out, out
    assert "9876543210" not in out and "ABCDE1234F" not in out


def test_trim_history():
    from quotagw.tokens import count_messages
    msgs = [{"role": "system", "content": "s"}] + [{"role": "user", "content": f"msg {i} " + "lorem ipsum " * 40} for i in range(30)]
    out = trim_history(msgs, token_budget=500, max_messages=20)
    assert out[0]["role"] == "system" and out[-1] == msgs[-1]   # newest turn always kept
    assert 2 <= len(out) <= 21 and count_messages(out) <= 500   # within budget, whatever the tokenizer


@pytest.fixture
def anyio_backend():
    return "asyncio"
