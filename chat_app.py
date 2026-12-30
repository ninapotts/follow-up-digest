"""Private chat page for quick questions to the agent.

Run locally:   uvicorn chat_app:app --port 8080      (then open http://localhost:8080)
On Cloud Run:  started by the Dockerfile.

Only Google accounts listed in OWNER_EMAILS can use it. Sign-in uses
"Sign in with Google"; the server checks every request's Google ID token.

Needs these settings (in .env locally, or Cloud Run variables):
  GOOGLE_OAUTH_CLIENT_ID   the Web client ID from Google Cloud (ends in .apps.googleusercontent.com)
  OWNER_EMAILS             who may sign in, e.g. "you@gmail.com, nick@npsoccer.com"
  plus the agent's usual keys (GOOGLE_API_KEY, ACUITY_*, SHEET_ID, ...)
"""
import os
import uuid

from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), "digest_agent", ".env"))

from fastapi import FastAPI, Header, HTTPException  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402
from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.auth.transport import requests as google_requests  # noqa: E402
from google.genai import types  # noqa: E402
from google.oauth2 import id_token  # noqa: E402
from pydantic import BaseModel  # noqa: E402

from digest_agent.agent import root_agent  # noqa: E402

CLIENT_ID = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "")
ALLOWED = {e.strip().lower() for e in os.getenv("OWNER_EMAILS", "").split(",") if e.strip()}
APP_NAME = "quick_chat"

app = FastAPI()
sessions = InMemorySessionService()
runner = Runner(agent=root_agent, app_name=APP_NAME, session_service=sessions)
user_sessions = {}          # email -> current chat session id


def signed_in_email(authorization: str) -> str:
    """Checks the Google ID token and returns the email if it's allowed."""
    if not CLIENT_ID or not ALLOWED:
        raise HTTPException(500, "Chat isn't set up: GOOGLE_OAUTH_CLIENT_ID or OWNER_EMAILS missing.")
    token = (authorization or "").removeprefix("Bearer ").strip()
    try:
        info = id_token.verify_oauth2_token(token, google_requests.Request(), CLIENT_ID)
    except Exception:
        raise HTTPException(401, "Please sign in again.")
    email = str(info.get("email", "")).lower()
    if not info.get("email_verified") or email not in ALLOWED:
        raise HTTPException(403, f"{email} isn't allowed to use this chat.")
    return email


class ChatIn(BaseModel):
    message: str
    new_chat: bool = False


@app.post("/api/chat")
async def chat(body: ChatIn, authorization: str = Header(default="")):
    email = signed_in_email(authorization)
    if body.new_chat or email not in user_sessions:
        session = await sessions.create_session(app_name=APP_NAME, user_id=email,
                                                session_id=str(uuid.uuid4()))
        user_sessions[email] = session.id
    message = types.Content(role="user", parts=[types.Part(text=body.message[:2000])])
    reply = ""
    async for event in runner.run_async(user_id=email, session_id=user_sessions[email],
                                        new_message=message):
        if event.is_final_response() and event.content and event.content.parts:
            reply = "".join(p.text or "" for p in event.content.parts)
    return {"reply": reply or "Sorry, I didn't get an answer. Try asking again."}


@app.get("/api/whoami")
async def whoami(authorization: str = Header(default="")):
    return {"email": signed_in_email(authorization)}


# ---------------------------------------------------------------------------
# "Mark contacted / followed up" buttons from the interest form email.
# The link is signed (MARK_SECRET), so it can't be forged. Opening the link
# only shows a confirm button; the box is ticked when that button is pressed
# (so email link-scanners can't tick boxes by accident).
# ---------------------------------------------------------------------------
from html import escape as _esc  # noqa: E402

from fastapi import Form  # noqa: E402

MARK_LABELS = {"contacted": "contacted", "follow_up": "followed up"}


def _mark_page(title: str, body: str) -> str:
    return (f'<!DOCTYPE html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{_esc(title)}</title></head><body style="font-family:-apple-system,Helvetica,Arial,'
            f'sans-serif;max-width:420px;margin:40px auto;padding:0 18px;text-align:center;">{body}</body></html>')


def _find_response(k: str):
    from digest_agent import interest as I
    ws, cols, responses = I.load_responses()
    hits = I.find(responses, key=k)
    return ws, cols, (hits[0] if hits else None)


@app.get("/mark", response_class=HTMLResponse)
async def mark_confirm(k: str, f: str, s: str):
    from digest_agent import interest as I
    if f not in MARK_LABELS or not I.check_signature(k, f, s):
        return HTMLResponse(_mark_page("Link not valid", "<h2>This link isn't valid.</h2>"), status_code=403)
    _ws, _cols, r = _find_response(k)
    if not r:
        return HTMLResponse(_mark_page("Not found", "<h2>Couldn't find that sign-up on the form.</h2>"), 404)
    if r[f]:
        return _mark_page("Already done", f"<h2>✓ {_esc(r['player'])} is already marked {MARK_LABELS[f]}.</h2>")
    return _mark_page("Confirm", f"""
      <h2>Mark {_esc(r['player'])} as {MARK_LABELS[f]}?</h2>
      <form method="post" action="/mark">
        <input type="hidden" name="k" value="{_esc(k)}"><input type="hidden" name="f" value="{_esc(f)}">
        <input type="hidden" name="s" value="{_esc(s)}">
        <button style="font-size:18px;padding:14px 26px;border:0;border-radius:10px;background:#1a73e8;
                color:#fff;font-weight:600;">✓ Yes, mark {MARK_LABELS[f]}</button>
      </form>""")


@app.post("/mark", response_class=HTMLResponse)
async def mark_do(k: str = Form(...), f: str = Form(...), s: str = Form(...)):
    from digest_agent import interest as I
    if f not in MARK_LABELS or not I.check_signature(k, f, s):
        return HTMLResponse(_mark_page("Link not valid", "<h2>This link isn't valid.</h2>"), status_code=403)
    ws, cols, r = _find_response(k)
    if not r:
        return HTMLResponse(_mark_page("Not found", "<h2>Couldn't find that sign-up on the form.</h2>"), 404)
    result = I.set_flag(ws, cols, r, f, by="Nick (email button)")
    if "error" in result:
        return _mark_page("Problem", f"<h2>{_esc(result['error'])}</h2>")
    return _mark_page("Done", f"<h2>✓ Marked {_esc(r['player'])} as {MARK_LABELS[f]}.</h2>"
                              f"<p style='color:#666'>The box is ticked on the interest form. You can close this page.</p>")


@app.get("/", response_class=HTMLResponse)
async def page():
    return PAGE.replace("__CLIENT_ID__", CLIENT_ID)


PAGE = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Coach Assistant">
<title>Coach Assistant</title>
<script src="https://accounts.google.com/gsi/client" async defer></script>
<style>
  :root { --blue:#1a73e8; --bg:#f6f7f9; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:-apple-system,Helvetica,Arial,sans-serif; background:var(--bg);
         height:100dvh; display:flex; flex-direction:column; }
  header { padding:14px 16px; background:#fff; border-bottom:1px solid #e3e3e3;
           display:flex; justify-content:space-between; align-items:center; }
  header b { font-size:17px; }
  header button { border:0; background:none; color:var(--blue); font-size:15px; }
  #signin { flex:1; display:flex; flex-direction:column; align-items:center; justify-content:center;
            gap:14px; padding:24px; text-align:center; color:#555; }
  #chat { flex:1; overflow-y:auto; padding:14px; display:none; }
  .msg { max-width:85%; padding:10px 13px; border-radius:16px; margin:6px 0; line-height:1.4;
         white-space:pre-wrap; word-wrap:break-word; font-size:15px; }
  .me { background:var(--blue); color:#fff; margin-left:auto; border-bottom-right-radius:4px; }
  .bot { background:#fff; border:1px solid #e3e3e3; border-bottom-left-radius:4px; }
  .bot a { color:var(--blue); }
  .hint { color:#888; font-size:13px; text-align:center; margin:10px 0; }
  .chips { display:flex; flex-wrap:wrap; gap:6px; justify-content:center; margin:8px 0 14px; }
  .chips button { border:1px solid #d0d7e2; background:#fff; border-radius:16px; padding:7px 11px;
                  font-size:13px; color:#333; }
  .chips button.fill { border-style:dashed; color:#1a73e8; }
  form { display:none; gap:8px; padding:10px; background:#fff; border-top:1px solid #e3e3e3;
         padding-bottom:max(10px, env(safe-area-inset-bottom)); }
  textarea { flex:1; resize:none; border:1px solid #ccc; border-radius:18px; padding:9px 13px;
             font:inherit; font-size:16px; max-height:120px; }
  form button { border:0; background:var(--blue); color:#fff; border-radius:18px; padding:0 16px;
                font-size:15px; font-weight:600; }
  form button:disabled { opacity:.5; }
</style></head>
<body>
<header><b>Coach Assistant</b><button id="newchat" style="display:none">New chat</button></header>
<div id="signin">
  <div>Sign in with the Google account you were given access with.</div>
  <div id="gbtn"></div>
  <div id="err" style="color:#b00"></div>
</div>
<div id="chat">
  <div class="hint">Ask about players, groups and who to text. Changes you ask for are saved to the Sheet.</div>
  <div class="chips">
    <button>Is there anyone else I should add to today's groups?</button>
    <button>Which groups have open spots this week?</button>
    <button>Who should I text today?</button>
    <button>Who filled out the interest form but isn't scheduled yet?</button>
    <button>Who's on the do-not-contact list?</button>
    <button>What message rules do you have?</button>
    <button>Show my current settings</button>
    <button class="fill">List all … born … on …</button>
    <button class="fill">What level is …?</button>
    <button class="fill">Write a text to …'s parent about …</button>
    <button class="fill">I contacted … from the interest form</button>
    <button class="fill">Skip … until …</button>
  </div>
  <div class="hint" style="margin-top:-6px;">Buttons with … fill in the box so you can add a name first.</div>
</div>
<form id="f"><textarea id="t" rows="1" placeholder="Ask anything…"></textarea><button id="send">Send</button></form>
<script>
let token = null, newChat = true;
const chat = document.getElementById('chat'), t = document.getElementById('t'), send = document.getElementById('send');

function linkify(text) {
  const esc = text.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
  // phone numbers become tap-to-text links
  return esc.replace(/(\\+?1[\\s.-]?)?\\(?(\\d{3})\\)?[\\s.-]?(\\d{3})[\\s.-]?(\\d{4})/g,
    (m, c, a, b, d) => `<a href="sms:+1${a}${b}${d}">${m}</a>`);
}
function add(text, who) {
  const d = document.createElement('div');
  d.className = 'msg ' + who;
  if (who === 'bot') d.innerHTML = linkify(text); else d.textContent = text;
  chat.appendChild(d); chat.scrollTop = chat.scrollHeight; return d;
}
function showChat() {
  document.getElementById('signin').style.display = 'none';
  chat.style.display = 'block'; document.getElementById('f').style.display = 'flex';
  document.getElementById('newchat').style.display = 'block';
}
function showSignIn(msg) {
  token = null;
  document.getElementById('signin').style.display = 'flex';
  chat.style.display = 'none'; document.getElementById('f').style.display = 'none';
  document.getElementById('err').textContent = msg || '';
  if (window.google) google.accounts.id.prompt();
}
async function onCredential(resp) {
  token = resp.credential;
  const r = await fetch('/api/whoami', {headers: {Authorization: 'Bearer ' + token}});
  if (r.ok) showChat(); else showSignIn((await r.json()).detail);
}
async function ask(text) {
  if (!text.trim()) return;
  add(text, 'me'); t.value = ''; send.disabled = true;
  const thinking = add('Thinking…', 'bot');
  try {
    const r = await fetch('/api/chat', {method:'POST',
      headers: {'Content-Type':'application/json', Authorization: 'Bearer ' + token},
      body: JSON.stringify({message: text, new_chat: newChat})});
    const data = await r.json();
    if (r.status === 401) { thinking.remove(); showSignIn('Your sign-in expired. Please sign in again.'); return; }
    thinking.innerHTML = linkify(r.ok ? data.reply : (data.detail || 'Something went wrong.'));
    newChat = false;
  } catch (e) { thinking.textContent = 'Could not reach the assistant. Check your connection.'; }
  send.disabled = false; chat.scrollTop = chat.scrollHeight;
}
document.getElementById('f').addEventListener('submit', e => { e.preventDefault(); ask(t.value); });
t.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); ask(t.value); } });
document.querySelectorAll('.chips button').forEach(b => b.addEventListener('click', () => {
  const text = b.textContent;
  if (!b.classList.contains('fill')) { ask(text); return; }
  // Put it in the box and select the first "…" so he can type the name.
  t.value = text; t.focus();
  const i = text.indexOf('…'); t.setSelectionRange(i, i + 1);
}));
document.getElementById('newchat').addEventListener('click', () => {
  newChat = true; chat.querySelectorAll('.msg').forEach(m => m.remove());
});
window.onload = () => {
  google.accounts.id.initialize({client_id: '__CLIENT_ID__', callback: onCredential, auto_select: true});
  google.accounts.id.renderButton(document.getElementById('gbtn'), {theme:'outline', size:'large', shape:'pill'});
  google.accounts.id.prompt();
};
</script>
</body></html>"""
