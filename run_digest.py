"""Runs the digest agent once and emails the result.

Run it locally:   python run_digest.py
GitHub Actions runs this same file every morning.
"""
import asyncio
import html
import json
import os
import re
import smtplib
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

from digest_agent.agent import root_agent  # noqa: E402

GMAIL_ADDRESS = os.environ["GMAIL_ADDRESS"]          # the account that sends
GMAIL_APP_PASSWORD = os.environ["GMAIL_APP_PASSWORD"]
DIGEST_TO = os.environ["DIGEST_TO"]                  # who gets the digest

PROMPT = (
    "Build today's digest. Call get_lapsed_clients with the default settings. "
    "Reply with ONLY a JSON array and nothing else, no code fences. Each item: "
    '{"name": ..., "phone": ..., "days_since_last_visit": ..., '
    '"total_past_visits": ..., "last_session_type": ..., "draft": ...} '
    'where "draft" is the text message you wrote for that person. '
    "If nobody qualifies, reply with []."
)


# ---------------------------------------------------------------------------
# 1. Run the agent once, with no chat window
# ---------------------------------------------------------------------------
async def run_agent() -> str:
    app_name = "digest_app"
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name=app_name, user_id="daily")
    runner = Runner(agent=root_agent, app_name=app_name, session_service=sessions)

    message = types.Content(role="user", parts=[types.Part(text=PROMPT)])
    final_text = ""
    async for event in runner.run_async(
        user_id="daily", session_id=session.id, new_message=message
    ):
        if event.is_final_response() and event.content and event.content.parts:
            final_text = "".join(p.text or "" for p in event.content.parts)
    return final_text


def parse_people(text: str) -> list:
    """Pulls the JSON array out of the agent's answer."""
    match = re.search(r"\[.*\]", text, re.DOTALL)
    if not match:
        raise ValueError(f"Agent did not return a list. It said:\n{text}")
    return json.loads(match.group(0))


# ---------------------------------------------------------------------------
# 2. Build the email
# ---------------------------------------------------------------------------
US_PHONE = re.compile(r"(?:\+?1[\s.\-]?)?\(?(\d{3})\)?[\s.\-]?(\d{3})[\s.\-]?(\d{4})")


def clean_phone(phone: str) -> str:
    """Pulls the FIRST real US phone number out of whatever Acuity stored
    (handles '(619) 555-1234', '+1 619.555.1234', two numbers in one field,
    extensions, etc.). Returns '+16195551234', or '' if none found."""
    match = US_PHONE.search(str(phone or ""))
    if not match:
        return ""
    return "+1" + "".join(match.groups())


def pretty_phone(phone: str) -> str:
    p = clean_phone(phone)
    return f"({p[2:5]}) {p[5:8]}-{p[8:]}" if p else "no phone on file"


def sms_link(phone: str, message: str) -> str:
    return f"sms:{clean_phone(phone)}?&body={quote(message)}"


def build_html(people: list) -> str:
    today = date.today().strftime("%A, %B %-d")
    if not people:
        body = "<p>Nobody needs a follow-up today. 🎉</p>"
    else:
        cards = []
        for p in people:
            name = html.escape(str(p.get("name", "")))
            first = html.escape(str(p.get("name", "")).split(" ")[0])
            draft = str(p.get("draft", ""))
            cards.append(f"""
            <div style="border:1px solid #ddd;border-radius:10px;padding:14px;margin:12px 0;">
              <div style="font-size:17px;font-weight:bold;">{name}</div>
              <div style="color:#666;font-size:14px;margin:4px 0 10px;">
                {p.get("total_past_visits", "?")} visits · last came
                {p.get("days_since_last_visit", "?")} days ago
                · {html.escape(str(p.get("last_session_type", "")))}
                <br>{pretty_phone(p.get("phone", ""))}
              </div>
              <div style="background:#f5f5f5;border-radius:8px;padding:10px;font-size:15px;">
                {html.escape(draft)}
              </div>
              <a href="{sms_link(p.get("phone", ""), draft)}"
                 style="display:inline-block;margin-top:10px;background:#1a73e8;color:#fff;
                        text-decoration:none;padding:10px 16px;border-radius:8px;font-weight:bold;">
                Text {first}
              </a>
            </div>""")
        body = "".join(cards)
    return f"""<html><body style="font-family:-apple-system,Helvetica,Arial,sans-serif;
        max-width:520px;margin:auto;padding:12px;">
        <h2 style="margin-bottom:4px;">Players to reach out to</h2>
        <div style="color:#666;">{today}</div>
        {body}
        </body></html>"""


def send_email(subject: str, html_body: str) -> None:
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = DIGEST_TO
    msg.attach(MIMEText(html_body, "html"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_ADDRESS, [DIGEST_TO], msg.as_string())


# ---------------------------------------------------------------------------
def main() -> None:
    answer = asyncio.run(run_agent())
    people = parse_people(answer)
    subject = f"Daily follow-ups: {len(people)} player(s) to text"
    send_email(subject, build_html(people))
    print(f"Sent digest with {len(people)} people to {DIGEST_TO}")


if __name__ == "__main__":
    main()
