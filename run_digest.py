"""Runs the digest agent once and emails the result.

    python run_digest.py winback    -> "Players to win back" email
    python run_digest.py sessions   -> "Tomorrow's sessions" email

GitHub Actions runs both every morning.
"""
import asyncio
import html
import json
import os
import re
import smtplib
import sys
from datetime import date
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import quote

from dotenv import load_dotenv

# Load keys from digest_agent/.env when running locally. On GitHub Actions
# there is no .env; the keys come from GitHub Secrets instead.
load_dotenv(os.path.join(os.path.dirname(__file__), "digest_agent", ".env"))

from google.adk.runners import Runner  # noqa: E402
from google.adk.sessions import InMemorySessionService  # noqa: E402
from google.genai import types  # noqa: E402

from digest_agent.agent import (  # noqa: E402
    get_upcoming_sessions,
    get_win_back_list,
    root_agent,
)

GMAIL_ADDRESS = os.environ["GMAIL_ADDRESS"]          # the account that sends
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]
# Who gets the digest: one address, or several separated by commas,
# e.g. "nina@gmail.com, brother@gmail.com"
DIGEST_TO = [e.strip() for e in os.environ["DIGEST_TO"].split(",") if e.strip()]
if not DIGEST_TO:
    raise SystemExit("DIGEST_TO is empty: add at least one email address.")

JSON_RULES = (
    "Reply with ONLY a JSON array and nothing else, no code fences. "
    'Each item: {"id": <the person\'s id exactly as the tool gave it>, '
    '"draft": <the text message you wrote>}. '
    "Include every person the tool returned. If there is nobody, reply []."
)
PROMPTS = {
    "winback": "Build today's win-back digest. Call get_win_back_list. " + JSON_RULES,
    "sessions": "Build tomorrow's session reminders. Call get_upcoming_sessions "
                "with days_ahead=1. " + JSON_RULES,
}

SECTIONS = [
    ("regulars_slipping", "🔥 Regulars slipping",
     "Came 3+ times, but nothing booked in 2–6 weeks."),
    ("new_players", "👋 New players",
     "Came once or twice in the last 6 weeks and haven't booked again."),
    ("been_a_while", "🕰️ Been a while",
     "Haven't been in for 7–14 weeks."),
]


# ---------------------------------------------------------------------------
# 1. Run the agent once, with no chat window
# ---------------------------------------------------------------------------
async def run_agent(prompt: str) -> str:
    app_name = "digest_app"
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app_name, user_id="daily")
    runner = Runner(agent=root_agent, app_name=app_name, session_service=sessions)

    message = types.Content(role="user", parts=[types.Part(text=prompt)])
    final_text = ""
    async for event in runner.run_async(
        user_id="daily", session_id=session.id, new_message=message
    ):
        if event.is_final_response() and event.content and event.content.parts:
            final_text = "".join(p.text or "" for p in event.content.parts)
    return final_text


def parse_drafts(text: str) -> dict:
    """Turns the agent's JSON answer into {id: draft}."""
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        raise ValueError(f"Agent did not return a list. It said:\n{text}")
    return {str(item["id"]): item["draft"] for item in json.loads(match.group(0))}


# ---------------------------------------------------------------------------
# 2. Phone numbers and text links
#    Names and phones always come straight from Acuity, never from the agent.
# ---------------------------------------------------------------------------
US_PHONE = re.compile(r"(?:\+?1[\s.\-]?)?\(?(\d{3})\)?[\s.\-]?(\d{3})[\s.\-]?(\d{4})")


def clean_phone(phone: str) -> str:
    """First real US number in the field, as +16195551234 ('' if none)."""
    match = US_PHONE.search(str(phone or ""))
    return "+1" + "".join(match.groups()) if match else ""


def pretty_phone(phone: str) -> str:
    p = clean_phone(phone)
    return f"({p[2:5]}) {p[5:8]}-{p[8:]}" if p else "no phone on file"


def sms_link(phone: str, message: str) -> str:
    return f"sms:{clean_phone(phone)}?&body={quote(message)}"


# ---------------------------------------------------------------------------
# 3. Build the emails
# ---------------------------------------------------------------------------
def card(name: str, details: str, phone: str, draft: str) -> str:
    first = html.escape(name.split(" ")[0]) if name else "them"
    button = (
        f'<a href="{sms_link(phone, draft)}" style="display:inline-block;margin-top:10px;'
        f'background:#1a73e8;color:#fff;text-decoration:none;padding:10px 16px;'
        f'border-radius:8px;font-weight:bold;">Text {first}</a>'
        if clean_phone(phone) else
        '<div style="margin-top:10px;color:#b00;">No phone number on file</div>'
    )
    return f"""
    <div style="border:1px solid #ddd;border-radius:10px;padding:14px;margin:10px 0;">
      <div style="font-size:17px;font-weight:bold;">{html.escape(name)}</div>
      <div style="color:#666;font-size:14px;margin:4px 0 10px;">
        {details}<br>{pretty_phone(phone)}</div>
      <div style="background:#f5f5f5;border-radius:8px;padding:10px;font-size:15px;">
        {html.escape(draft)}</div>
      {button}
    </div>"""


def page(title: str, subtitle: str, body: str) -> str:
    return f"""<html><body style="font-family:-apple-system,Helvetica,Arial,sans-serif;
        max-width:520px;margin:auto;padding:12px;">
        <h2 style="margin-bottom:2px;">{title}</h2>
        <div style="color:#666;margin-bottom:8px;">{subtitle}</div>
        {body}</body></html>"""


def build_winback(data: dict, drafts: dict):
    total = sum(len(data.get(key, [])) for key, _, _ in SECTIONS)
    today = date.today().strftime("%A, %B %d")
    if total == 0:
        return "Win-back: nobody to text today", page(
            "Players to win back", today, "<p>Nobody needs a follow-up today.</p>")

    parts = []
    for key, title, why in SECTIONS:
        people = data.get(key, [])
        if not people:
            continue
        parts.append(
            f'<h3 style="margin:22px 0 2px;">{title} ({len(people)})</h3>'
            f'<div style="color:#666;font-size:14px;">{why}</div>')
        for p in people:
            details = (f'{p["total_past_visits"]} visits · last came '
                       f'{p["days_since_last_visit"]} days ago · '
                       f'{html.escape(p["last_session_type"])}')
            parts.append(card(p["name"], details, p["phone"],
                              drafts.get(str(p["id"]), "")))
    return (f"Win-back: {total} player(s) to text",
            page("Players to win back", today, "".join(parts)))


def build_sessions(data: dict, drafts: dict):
    sessions = data.get("sessions", [])
    title = f"Sessions for {data.get('date', 'tomorrow')}"
    if not sessions:
        return "No sessions tomorrow", page(title, "", "<p>Nothing booked tomorrow.</p>")

    parts, current_time = [], None
    for s in sessions:
        if s["time"] != current_time:
            current_time = s["time"]
            parts.append(f'<h3 style="margin:22px 0 2px;">🕓 {current_time}</h3>')
        coach = "with you" if s.get("with_owner") else (
            f'with {s["coach"]}' if s.get("coach") else "")
        details = html.escape(" · ".join(x for x in [s["session_type"], coach] if x))
        parts.append(card(s["name"], details, s["phone"], drafts.get(str(s["id"]), "")))
    return (f"Reminders: {len(sessions)} session(s) tomorrow",
            page(title, f"{len(sessions)} player(s) to remind", "".join(parts)))


def send_email(subject: str, html_body: str) -> None:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = ", ".join(DIGEST_TO)
    msg.attach(MIMEText(html_body, "html"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_ADDRESS, DIGEST_TO, msg.as_string())


# ---------------------------------------------------------------------------
def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "winback"
    if mode not in PROMPTS:
        sys.exit("Usage: python run_digest.py [winback|sessions]")

    # The data comes straight from the code (names, phones, dates).
    data = get_win_back_list() if mode == "winback" else get_upcoming_sessions(1)
    if "error" in data:
        sys.exit(f"Acuity problem: {data['error']}")

    # The agent writes the texts.
    drafts = parse_drafts(asyncio.run(run_agent(PROMPTS[mode])))

    builder = build_winback if mode == "winback" else build_sessions
    subject, html_body = builder(data, drafts)
    send_email(subject, html_body)
    print(f"Sent '{subject}' to {', '.join(DIGEST_TO)}")


if __name__ == "__main__":
    main()
