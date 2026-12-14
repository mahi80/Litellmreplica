"""Tool calls + images across OpenAI, Anthropic, Gemini and Bedrock (native)."""
import base64
import json

import pytest

from conftest import LAST, PNG, make_gateway

TOOLS = [{"type": "function", "function": {"name": "get_weather", "description": "Weather for a city",
                                           "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                                                          "required": ["city"], "additionalProperties": False}}}]
ASK = [{"role": "user", "content": "weather in Noida?"}]
IMG = [{"role": "user", "content": [{"type": "text", "text": "what is this?"},
                                    {"type": "image_url", "image_url": {"url": PNG}}]}]


@pytest.fixture
def gw(tmp_path):
    return make_gateway(f"sqlite:///{tmp_path}/p.db", daily=0)[1]


@pytest.mark.anyio
@pytest.mark.parametrize("model,deployment", [("default", "openai/gpt-4o-mini"), ("claude", "anthropic/claude-haiku"),
                                              ("gemini", "gemini/gemini-flash"),
                                              ("bedrock", "bedrock/us.anthropic.claude-haiku")])
async def test_tool_calls_every_provider(gw, fake_bedrock, model, deployment):
    r = await gw.chat("u", ASK, model=model, params={"tools": TOOLS, "tool_choice": "auto"})
    assert r.deployment == deployment and r.finish_reason == "tool_calls"
    assert len(r.tool_calls) == 1
    tc = r.tool_calls[0]
    assert tc["type"] == "function" and tc["id"] and tc["function"]["name"] == "get_weather"
    assert json.loads(tc["function"]["arguments"]) == {"city": "Noida"}
    assert r.usage_exact and r.total_tokens > 0


@pytest.mark.anyio
async def test_tool_definitions_translated(gw, fake_bedrock):
    await gw.chat("u", ASK, model="claude", params={"tools": TOOLS, "tool_choice": "required", "parallel_tool_calls": False})
    a = LAST["anthropic"]
    assert a["tools"][0]["input_schema"]["required"] == ["city"]
    assert a["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}
    await gw.chat("u", ASK, model="gemini", params={"tools": TOOLS, "tool_choice": {"type": "function", "function": {"name": "get_weather"}}})
    g = LAST["gemini"]
    decl = g["tools"][0]["functionDeclarations"][0]
    assert "additionalProperties" not in decl["parameters"]  # cleaned for Gemini
    assert g["toolConfig"]["functionCallingConfig"] == {"mode": "ANY", "allowedFunctionNames": ["get_weather"]}
    await gw.chat("u", ASK, model="bedrock", params={"tools": TOOLS, "tool_choice": "required"})
    b = fake_bedrock.requests[-1]
    assert b["toolConfig"]["tools"][0]["toolSpec"]["inputSchema"]["json"]["required"] == ["city"]
    assert b["toolConfig"]["toolChoice"] == {"any": {}}


@pytest.mark.anyio
async def test_tool_result_round_trip(gw, fake_bedrock):
    convo = ASK + [
        {"role": "assistant", "content": None, "tool_calls": [{"id": "call_9", "type": "function",
                                                               "function": {"name": "get_weather", "arguments": '{"city":"Noida"}'}}]},
        {"role": "tool", "tool_call_id": "call_9", "content": '{"temp_c": 31}'}]
    await gw.chat("u", convo, model="claude", params={"tools": TOOLS})
    msgs = LAST["anthropic"]["messages"]
    assert msgs[1]["content"][0] == {"type": "tool_use", "id": "call_9", "name": "get_weather", "input": {"city": "Noida"}}
    assert msgs[2]["content"][0]["type"] == "tool_result" and msgs[2]["content"][0]["tool_use_id"] == "call_9"
    await gw.chat("u", convo, model="gemini", params={"tools": TOOLS})
    c = LAST["gemini"]["contents"]
    assert c[1]["parts"][0]["functionCall"]["name"] == "get_weather"
    assert c[2]["parts"][0]["functionResponse"] == {"name": "get_weather", "response": {"temp_c": 31}}
    await gw.chat("u", convo, model="bedrock", params={"tools": TOOLS})
    m = fake_bedrock.requests[-1]["messages"]
    assert m[1]["content"][0]["toolUse"]["toolUseId"] == "call_9"
    assert m[2]["content"][0]["toolResult"]["toolUseId"] == "call_9"


@pytest.mark.anyio
async def test_images_every_provider(gw, fake_bedrock):
    r = await gw.chat("u", IMG, model="default")
    assert LAST["openai"]["messages"][0]["content"][1]["image_url"]["url"] == PNG  # passed through as-is
    r = await gw.chat("u", IMG, model="claude")
    blk = LAST["anthropic"]["messages"][0]["content"][1]
    assert blk == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}}
    r = await gw.chat("u", IMG, model="gemini")
    assert LAST["gemini"]["contents"][0]["parts"][1]["inlineData"]["mimeType"] == "image/png"
    r = await gw.chat("u", IMG, model="bedrock")
    img = fake_bedrock.requests[-1]["messages"][0]["content"][1]["image"]
    assert img["format"] == "png" and img["source"]["bytes"] == base64.b64decode("iVBORw0KGgo=")
    assert r.text == "Hi from bedrock"


@pytest.mark.anyio
async def test_gemini_and_bedrock_text_usage(gw, fake_bedrock):
    r = await gw.chat("u", [{"role": "system", "content": "be brief"}, *ASK], model="gemini")
    assert (r.text, r.prompt_tokens, r.completion_tokens) == ("Hi from gemini", 9, 4)
    assert LAST["gemini"]["systemInstruction"] == {"parts": [{"text": "be brief"}]}
    r = await gw.chat("u", ASK, model="bedrock", params={"temperature": 0.2})
    assert (r.text, r.total_tokens) == ("Hi from bedrock", 10)
    assert fake_bedrock.requests[-1]["inferenceConfig"]["temperature"] == 0.2


@pytest.mark.anyio
async def test_bedrock_throttling_maps_to_retryable(gw, monkeypatch):
    import quotagw.providers.bedrock as b

    class Boom:
        def converse_stream(self, **kw):
            e = Exception("slow down")
            e.response = {"Error": {"Code": "ThrottlingException"}, "ResponseMetadata": {"HTTPStatusCode": 429}}
            raise e
    monkeypatch.setattr(b, "get_client", lambda d: Boom())
    with pytest.raises(Exception) as ei:
        await gw.chat("u", ASK, model="bedrock")
    assert getattr(ei.value, "status", None) == 429
    assert gw.quota.usage("u")["reserved"] == 0  # reservation released
