from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
import json
app=FastAPI()
@app.post("/v1/chat/completions")
async def c(r:Request):
    b=await r.json()
    def g():
        for w in ["Hello ","from ","mock"]:
            yield "data: "+json.dumps({"choices":[{"delta":{"content":w}}]})+"\n\n"
        yield "data: "+json.dumps({"choices":[],"usage":{"total_tokens":400}})+"\n\n"
        yield "data: [DONE]\n\n"
    return StreamingResponse(g(),media_type="text/event-stream")
