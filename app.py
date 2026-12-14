"""Chatbot with sign-in + daily token cap.  Run:  uvicorn app:app --reload"""
import hashlib
import hmac
import os
import secrets
import sqlite3

from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from itsdangerous import BadSignature, URLSafeTimedSerializer

from adapter import QuotaExceeded, from_env
from quota import TokenQuota

DB = os.getenv("DB_PATH", "app.db")
quota = TokenQuota(DB, default_limit=int(os.getenv("DAILY_TOKEN_LIMIT", "50000")), tz=os.getenv("QUOTA_TZ", "Asia/Kolkata"))
llm = from_env(quota)
signer = URLSafeTimedSerializer(os.getenv("SECRET_KEY", "change-me"), salt="session")
app = FastAPI()

with sqlite3.connect(DB) as c:
    c.execute("CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY, salt TEXT, pw_hash TEXT)")


# ---------------- auth ----------------
def _hash(pw: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), salt.encode(), 200_000).hex()


def current_user(req: Request) -> str | None:
    try:
        return signer.loads(req.cookies.get("session", ""), max_age=7 * 86400)
    except BadSignature:
        return None


def _login_response(username: str):
    r = RedirectResponse("/", status_code=303)
    r.set_cookie("session", signer.dumps(username), httponly=True, samesite="lax", max_age=7 * 86400)
    return r


@app.post("/signup")
def signup(username: str = Form(...), password: str = Form(...)):
    salt = secrets.token_hex(16)
    try:
        with sqlite3.connect(DB) as c:
            c.execute("INSERT INTO users VALUES(?,?,?)", (username, salt, _hash(password, salt)))
    except sqlite3.IntegrityError:
        return HTMLResponse(LOGIN_HTML.replace("{msg}", "Username taken"), status_code=400)
    return _login_response(username)


@app.post("/login")
def login(username: str = Form(...), password: str = Form(...)):
    with sqlite3.connect(DB) as c:
        row = c.execute("SELECT salt, pw_hash FROM users WHERE username=?", (username,)).fetchone()
    if not row or not hmac.compare_digest(_hash(password, row[0]), row[1]):
        return HTMLResponse(LOGIN_HTML.replace("{msg}", "Wrong username or password"), status_code=401)
    return _login_response(username)


@app.get("/logout")
def logout():
    r = RedirectResponse("/", status_code=303)
    r.delete_cookie("session")
    return r


# ---------------- api ----------------
@app.get("/api/usage")
def usage(req: Request):
    user = current_user(req) or _deny()
    return quota.usage(user)


@app.post("/api/chat")
async def chat(req: Request):
    user = current_user(req) or _deny()
    messages = (await req.json())["messages"][-20:]  # keep last 20 turns; history costs tokens too
    try:
        gen = llm.stream(user, messages)
        first = await gen.__anext__()  # surfaces QuotaExceeded before we start streaming
    except QuotaExceeded as e:
        return JSONResponse({"error": "quota_exceeded", "message": str(e), "used": e.used,
                             "limit": e.limit, "resets_at": e.resets_at}, status_code=429)
    except StopAsyncIteration:
        return StreamingResponse(iter([""]), media_type="text/plain")

    async def body():
        yield first
        async for piece in gen:
            yield piece
    return StreamingResponse(body(), media_type="text/plain")


def _deny():
    raise HTTPException(401, "Sign in first")


# ---------------- ui ----------------
@app.get("/", response_class=HTMLResponse)
def home(req: Request):
    user = current_user(req)
    return CHAT_HTML.replace("{user}", user) if user else LOGIN_HTML.replace("{msg}", "")


LOGIN_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Sign in</title><style>body{font-family:system-ui;max-width:360px;margin:15vh auto;padding:0 16px}
input,button{width:100%;padding:10px;margin:6px 0;box-sizing:border-box}.m{color:#c00}</style>
<h2>Sign in</h2><p class=m>{msg}</p>
<form method=post action=/login><input name=username placeholder=Username required>
<input name=password type=password placeholder=Password required><button>Sign in</button>
<button formaction=/signup>Create account</button></form>"""

CHAT_HTML = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>Chat</title><style>
body{font-family:system-ui;max-width:760px;margin:0 auto;padding:12px;display:flex;flex-direction:column;height:100vh;box-sizing:border-box}
#log{flex:1;overflow:auto}.u,.a{padding:8px 12px;border-radius:10px;margin:6px 0;white-space:pre-wrap}
.u{background:#e8f0fe;margin-left:20%}.a{background:#f3f3f3;margin-right:20%}
#bar{height:6px;background:#eee;border-radius:3px}#fill{height:100%;background:#2a7;border-radius:3px;width:0}
#banner{display:none;background:#fde2e1;color:#900;padding:10px;border-radius:8px;margin:8px 0}
form{display:flex;gap:8px}textarea{flex:1;padding:8px}small{color:#666}</style>
<div><b>{user}</b> · <a href=/logout>logout</a><br><small id=ut></small><div id=bar><div id=fill></div></div></div>
<div id=banner></div><div id=log></div>
<form id=f><textarea id=q rows=2 placeholder="Ask something..."></textarea><button id=send>Send</button></form>
<script>
const msgs=[];const $=id=>document.getElementById(id);
function blocked(resetsAt){const t=new Date(resetsAt).toLocaleString();
 $('banner').style.display='block';$('banner').textContent='Daily token limit reached. Chat unlocks at '+t+'.';
 $('q').disabled=$('send').disabled=true;}
async function refresh(){const u=await (await fetch('/api/usage')).json();
 const pct=Math.min(100,100*(u.used+u.reserved)/u.limit);$('fill').style.width=pct+'%';
 $('fill').style.background=pct>90?'#d33':pct>70?'#e90':'#2a7';
 $('ut').textContent=`${u.used.toLocaleString()} / ${u.limit.toLocaleString()} tokens today · resets ${new Date(u.resets_at).toLocaleTimeString([], {hour:'2-digit',minute:'2-digit'})}`;
 if(u.remaining<32) blocked(u.resets_at);
 else {$('banner').style.display='none';$('q').disabled=$('send').disabled=false;}}
function add(cls,t){const d=document.createElement('div');d.className=cls;d.textContent=t;$('log').append(d);$('log').scrollTop=1e9;return d;}
$('f').onsubmit=async e=>{e.preventDefault();const q=$('q').value.trim();if(!q)return;$('q').value='';
 add('u',q);msgs.push({role:'user',content:q});const d=add('a','…');
 const r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({messages:msgs})});
 if(r.status===429){const j=await r.json();d.remove();msgs.pop();blocked(j.resets_at);return refresh();}
 if(!r.ok){d.textContent='Error '+r.status;msgs.pop();return;}
 const rd=r.body.getReader(),dec=new TextDecoder();let t='';d.textContent='';
 while(true){const {done,value}=await rd.read();if(done)break;t+=dec.decode(value,{stream:true});d.textContent=t;$('log').scrollTop=1e9;}
 msgs.push({role:'assistant',content:t});refresh();};
refresh();setInterval(refresh,60000); // auto-unlocks after midnight
</script>"""
