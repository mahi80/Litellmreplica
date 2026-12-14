"""Fake OpenAI-compatible server for manual runs:
    uvicorn tests.mock_llm:app --port 9001
    LLM_BASE_URL=http://127.0.0.1:9001/v1 LLM_API_KEY=x uvicorn app:app
"""
import json

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()


@app.post("/v1/chat/completions")
async def completions(r: Request):
    await r.json()

    def gen():
        for w in ["Hello ", "from ", "the ", "mock ", "model."]:
            yield "data: " + json.dumps({"choices": [{"delta": {"content": w}}]}) + "\n\n"
        yield "data: " + json.dumps({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 5}}) + "\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")
