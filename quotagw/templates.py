"""Server-rendered HTML (no build step, no JS framework)."""
from datetime import datetime
from html import escape as e

CSS = """
*{box-sizing:border-box}body{font-family:system-ui,-apple-system,sans-serif;margin:0;color:#1d1d1f;background:#fafafa}
a{color:#0a66c2}input,select,button,textarea{font:inherit;padding:8px 10px;border:1px solid #ccc;border-radius:8px;background:#fff}
button{background:#0a66c2;color:#fff;border:0;cursor:pointer}button.sec{background:#eee;color:#222}button.red{background:#c62828}
.wrap{max-width:820px;margin:0 auto;padding:12px}.card{background:#fff;border:1px solid #e5e5e5;border-radius:12px;padding:14px;margin:10px 0}
table{border-collapse:collapse;width:100%;font-size:14px}td,th{padding:6px 8px;border-bottom:1px solid #eee;text-align:left;vertical-align:middle}
th{background:#f5f5f5}.muted{color:#666;font-size:13px}.nav{display:flex;gap:12px;align-items:center;flex-wrap:wrap}
.bar{height:6px;background:#eee;border-radius:3px;overflow:hidden}.bar>div{height:100%;width:0;background:#2a7}
.err{color:#c62828}.ok{color:#2e7d32}code{background:#f1f1f1;padding:2px 6px;border-radius:4px;word-break:break-all}
"""


def page(title: str, body: str, user: dict | None = None) -> str:
    nav = ""
    if user:
        admin = ' · <a href="/admin">Admin</a>' if user.get("is_admin") else ""
        nav = (f'<div class="nav"><b>{e(user["username"])}</b> · <a href="/">Chat</a> · '
               f'<a href="/account">Account &amp; API keys</a>{admin} · <a href="/logout">Logout</a></div>')
    return (f'<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)}</title><style>{CSS}</style></head><body><div class="wrap">{nav}{body}</div></body></html>')


def login(msg: str = "", allow_signup: bool = True) -> str:
    signup = '<button class="sec" formaction="/signup">Create account</button>' if allow_signup else ""
    return page("Sign in", f"""
<div class="card" style="max-width:380px;margin:12vh auto">
 <h2 style="margin-top:0">Sign in</h2><p class="err">{e(msg)}</p>
 <form method="post" action="/login" style="display:grid;gap:8px">
  <input name="username" placeholder="Username" required autocomplete="username">
  <input name="password" type="password" placeholder="Password" required minlength="8" autocomplete="current-password">
  <button>Sign in</button>{signup}
 </form></div>""")


def chat(user: dict) -> str:
    return page("Chat", CHAT_BODY, user)


CHAT_BODY = """
<style>.wrap{display:flex;flex-direction:column;height:100vh}#log{flex:1;overflow:auto}
.u,.a{padding:8px 12px;border-radius:10px;margin:6px 0;white-space:pre-wrap;line-height:1.4}
.u{background:#e8f0fe;margin-left:15%}.a{background:#fff;border:1px solid #eee;margin-right:15%}
#banner{display:none;background:#fde2e1;color:#900;padding:10px;border-radius:8px;margin:8px 0}
#f{display:flex;gap:8px}#q{flex:1;resize:none}.row{display:flex;gap:8px;margin:8px 0}.row select{flex:1}</style>
<div class="muted" id="ut" style="margin-top:8px"></div><div class="bar"><div id="fill"></div></div>
<div class="row"><select id="conv"><option value="">+ New chat</option></select>
 <select id="model" style="flex:0 0 38%"></select><button class="sec" id="del" title="Delete chat">🗑</button></div>
<div id="banner"></div><div id="log"></div>
<form id="f"><textarea id="q" rows="2" placeholder="Ask something…"></textarea><button id="send">Send</button></form>
<script>
const $=id=>document.getElementById(id);let busy=false;
const fmt=n=>n==null?'∞':Number(n).toLocaleString();
function lock(on,msg){$('banner').style.display=on?'block':'none';if(msg)$('banner').textContent=msg;$('q').disabled=$('send').disabled=on;}
async function refresh(){const r=await fetch('/api/usage');if(r.status===401)return location.reload();const u=await r.json();
 const dl=u.limit?`${fmt(u.used)} / ${fmt(u.limit)} today`:`${fmt(u.used)} today (no daily cap)`;
 const ml=u.limit_month?` · ${fmt(u.used_month)} / ${fmt(u.limit_month)} this month`:'';
 $('ut').textContent=`${dl}${ml} · plan ${u.plan} · $${u.cost_month_usd.toFixed(4)} this month`;
 const p=u.limit?Math.min(100,100*(u.used+u.reserved)/u.limit):(u.limit_month?Math.min(100,100*(u.used_month+u.reserved)/u.limit_month):0);
 $('fill').style.width=p+'%';$('fill').style.background=p>90?'#d33':p>70?'#e90':'#2a7';
 if(u.remaining!==null&&u.remaining<32)lock(true,`${u.blocked_by==='monthly'?'Monthly':'Daily'} token limit reached. Chat unlocks ${new Date(u.resets_at).toLocaleString()}.`);
 else if(!busy)lock(false);}
function add(cls,t){const d=document.createElement('div');d.className=cls;d.textContent=t;$('log').append(d);$('log').scrollTop=1e9;return d;}
async function loadConvs(sel){const cs=await (await fetch('/api/conversations')).json();
 $('conv').innerHTML='<option value="">+ New chat</option>'+cs.map(c=>`<option value="${c.id}">${c.title.replace(/[<&]/g,'')}</option>`).join('');
 if(sel)$('conv').value=sel;}
$('conv').onchange=async()=>{$('log').innerHTML='';const id=$('conv').value;if(!id)return;
 const ms=await (await fetch('/api/conversations/'+id)).json();ms.forEach(m=>add(m.role==='user'?'u':'a',m.content));};
$('del').onclick=async()=>{const id=$('conv').value;if(!id)return;await fetch('/api/conversations/'+id,{method:'DELETE'});$('log').innerHTML='';loadConvs();};
$('q').onkeydown=ev=>{if(ev.key==='Enter'&&!ev.shiftKey){ev.preventDefault();$('f').requestSubmit();}};
$('f').onsubmit=async ev=>{ev.preventDefault();const q=$('q').value.trim();if(!q||busy)return;busy=true;$('q').value='';
 add('u',q);const d=add('a','…');
 try{const r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json'},
   body:JSON.stringify({message:q,conversation_id:$('conv').value||null,model:$('model').value})});
  if(!r.ok){const j=await r.json().catch(()=>({message:'Error '+r.status}));d.remove();
   if(r.status===429)lock(true,j.message);else add('a','⚠ '+(j.message||j.detail||r.status));return;}
  const cid=r.headers.get('X-Conversation-Id');if(cid&&$('conv').value!==cid)await loadConvs(cid);
  const rd=r.body.getReader(),dec=new TextDecoder();let t='';d.textContent='';
  while(true){const {done,value}=await rd.read();if(done)break;t+=dec.decode(value,{stream:true});d.textContent=t;$('log').scrollTop=1e9;}
 }finally{busy=false;refresh();}};
(async()=>{const ms=await (await fetch('/api/models')).json();$('model').innerHTML=ms.map(m=>`<option>${m}</option>`).join('');
 await loadConvs();refresh();setInterval(refresh,60000);})();
</script>"""


def account(user: dict, usage: dict, keys: list[dict], new_key: str | None, base_url: str) -> str:
    def key_row(k):
        status = '<span class="err">revoked</span>' if k["revoked"] else '<span class="ok">active</span>'
        revoke = "" if k["revoked"] else (f'<form method="post" action="/account/keys/{e(k["prefix"])}/revoke">'
                                          f'<button class="red">Revoke</button></form>')
        created = datetime.fromtimestamp(k["created_at"]).strftime("%Y-%m-%d")
        return (f"<tr><td><code>{e(k['prefix'])}…</code></td><td>{e(k['name'] or '')}</td>"
                f"<td>{created}</td><td>{status}</td><td>{revoke}</td></tr>")

    rows = "".join(key_row(k) for k in keys)
    shown = (f'<div class="card" style="border-color:#2a7"><b>New key, copy it now (shown only once):</b><br>'
             f'<code>{e(new_key)}</code></div>') if new_key else ""
    lim = lambda v: f"{v:,}" if v else "unlimited"  # noqa: E731
    return page("Account", f"""
<h2>Account</h2>
<div class="card">Plan <b>{e(usage['plan'])}</b> · today {usage['used']:,} / {lim(usage['limit'])}
 · this month {usage['used_month']:,} / {lim(usage['limit_month'])} · cost this month ${usage['cost_month_usd']:.4f}</div>
{shown}
<div class="card"><h3 style="margin-top:0">API keys</h3>
<p class="muted">Use any OpenAI SDK. Calls count against the same quota as the chat.</p>
<pre style="background:#f5f5f5;padding:10px;border-radius:8px;overflow:auto;font-size:13px">from openai import OpenAI
client = OpenAI(base_url="{e(base_url)}v1", api_key="sk-qgw-...")
client.chat.completions.create(model="default", messages=[{{"role": "user", "content": "hi"}}])</pre>
<form method="post" action="/account/keys" style="display:flex;gap:8px"><input name="name" placeholder="Key name, e.g. my-script" style="flex:1">
<button>Create key</button></form>
<table style="margin-top:10px"><tr><th>Key</th><th>Name</th><th>Created</th><th>Status</th><th></th></tr>{rows}</table></div>
""", user)


def admin(user, users, today_usage, month_usage, plans, daily, models, day) -> str:
    plan_opts = lambda cur: "".join(f'<option {"selected" if p == cur else ""}>{e(p)}</option>' for p in plans)  # noqa: E731
    v = lambda x: "" if x is None else str(x)  # noqa: E731
    urows = ""
    for u in users:
        n = e(u["username"])
        td = today_usage.get(u["username"], (0, 0, 0.0))
        tm = month_usage.get(u["username"], (0, 0.0))
        urows += f"""<tr><form method="post" action="/admin/users/{n}">
<td><b>{n}</b></td><td><select name="plan">{plan_opts(u['plan'])}</select></td>
<td><input name="daily_limit" value="{v(u['daily_limit'])}" placeholder="plan" size="8"></td>
<td><input name="monthly_limit" value="{v(u['monthly_limit'])}" placeholder="plan" size="9"></td>
<td>{td[0]:,}<br><span class=muted>{td[1]} req</span></td><td>{tm[0]:,}<br><span class=muted>${tm[1]:.4f}</span></td>
<td><input type="checkbox" name="is_admin" {"checked" if u['is_admin'] else ""}></td>
<td><input type="checkbox" name="disabled" {"checked" if u['disabled'] else ""}></td>
<td><button>Save</button></td></form>
<td><form method="post" action="/admin/users/{n}/reset"><button class="sec">Reset today</button></form></td></tr>"""
    peak = max([d[1] for d in daily] + [1])
    bars = "".join(
        f'<div title="{d[0]}: {d[1]:,} tokens, {d[2]} req, ${d[3]:.4f}" style="flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center">'
        f'<div style="width:70%;max-width:36px;background:#0a66c2;border-radius:3px 3px 0 0;height:{max(2, int(120 * d[1] / peak))}px"></div>'
        f'<div class="muted" style="font-size:10px">{d[0][5:]}</div></div>' for d in daily) or '<p class="muted">No usage yet</p>'
    mrows = "".join(f"<tr><td>{e(m[0] or '')}</td><td>{m[1]}</td><td>{m[2]:,}</td><td>${m[3]:.4f}</td><td>{m[4]:.0f} ms</td><td>{m[5]}</td></tr>"
                    for m in models)
    plan_txt = " · ".join(f"<b>{e(p)}</b>: {c.get('daily_tokens') or '∞'}/day, {c.get('monthly_tokens') or '∞'}/month"
                          for p, c in plans.items())
    return page("Admin", f"""
<h2>Admin</h2><p class="muted">Today: {e(day)} · Plans: {plan_txt}. Leave a limit blank to use the plan's; 0 = unlimited.</p>
<div class="card"><h3 style="margin-top:0">Tokens per day (last 14 days)</h3><div style="display:flex;gap:4px;height:150px;align-items:flex-end">{bars}</div></div>
<div class="card" style="overflow-x:auto"><h3 style="margin-top:0">Users</h3><table>
<tr><th>User</th><th>Plan</th><th>Daily limit</th><th>Monthly limit</th><th>Today</th><th>Month</th><th>Admin</th><th>Disabled</th><th></th><th></th></tr>
{urows}</table></div>
<div class="card" style="overflow-x:auto"><h3 style="margin-top:0">Models (last 14 days)</h3><table>
<tr><th>Model</th><th>Requests</th><th>Tokens</th><th>Cost</th><th>Avg latency</th><th>Errors/blocked</th></tr>{mrows}</table></div>
""", user)
