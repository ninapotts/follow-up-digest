"""Runs the digest agent once and emails the result.

    python run_digest.py winback    -> "Who to text today" email (daily, 6:45am)
    python run_digest.py interest   -> "New player interest form updates" email (daily)
    python run_digest.py preview    -> same email, but nobody is recorded in the
                                       Contact Log and replies are left alone (for testing)
    python run_digest.py replies    -> handle new email replies and confirm (hourly)
    python run_digest.py sessions   -> "Tomorrow's sessions" email (not scheduled)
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
import replies  # noqa: E402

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
    "winback": "Build today's digest. Call get_win_back_list. Write a text for every "
               "person in every section AND every filler and new_to_group person in "
               "group_openings. " + JSON_RULES,
    "sessions": "Build tomorrow's session reminders. Call get_upcoming_sessions "
                "with days_ahead=1. " + JSON_RULES,
}

SECTIONS = [
    ("weekly_regulars", "📅 Weekly regulars not booked",
     "Trained {weekly_min_weeks}+ of the last {weekly_window_weeks} weeks, "
     "but nothing booked in the next {book_ahead_days} days."),
    ("regulars_slipping", "🔥 Regulars slipping",
     "Came {regular_min_visits}+ times, but nothing booked in {regular_min_days}–{regular_max_days} days."),
    ("first_time_campers", "⛺ First-time campers",
     "Their first time with you was a camp in the last {camp_days} days. "
     "Suggesting {camp_offer} as the next step."),
    ("recent_campers", "🏕️ Recent camp players",
     "Players from a camp in the last {camp_days} days with nothing booked since."),
    ("new_players", "👋 One or two sessions, never rebooked",
     "Came once or twice, {new_min_days}–{new_max_days} days ago, and haven't booked again."),
    ("been_a_while", "🕰️ Been a while",
     "Haven't been in for {regular_max_days}–{max_days_since_last} days."),
]

REPLY_PROMPT = (
    "The owner replied to the daily email. Their message:\n\"\"\"\n{body}\n\"\"\"\n"
    "Do what it asks using your tools. Then reply with ONLY a short plain-text "
    "summary: one line per change you made or question you answered, each line "
    "starting with '- '. If nothing needed doing, reply '- No changes needed.'"
)

HELP_ITEMS = [
    ("Skip someone", "Don't text Jane Doe anymore, she moved"),
    ("Pause someone", "Maria's injured, skip her until March 1"),
    ("Bring someone back", "Add Jane Doe back to the list"),
    ("Update a player", "Set Liam Garcia's classification to B+"),
    ("Add a note", "Note for Sam Lee: Tuesdays only"),
    ("Change the timing", "Wait 3 weeks before regulars count as slipping"),
    ("Change the size", "Only show 3 people per section"),
    ("Change the cooldown", "Don't show the same person again for a month"),
    ("Rename the email", "Call this email 'Daily player check-ins'"),
    ("Group playing up", "Let strong players play up 2 years"),
    ("Group rating match", "Allow players up to 2 rating steps below the group"),
    ("Sign your texts", "End every text with '- Coach Nick'"),
    ("Change the wording", "On Mondays, start with 'Hope you had a good weekend'"),
    ("Mention something", "Mention winter camp Dec 22–24 until Dec 21"),
    ("Stop a wording rule", "Stop mentioning winter camp"),
    ("Interest form", "I contacted the Lopez family / Who filled out the form but isn't scheduled?"),
    ("Ask a question", "What level is Jake Miller? / Who's on the do-not-contact list?"),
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


def process_replies() -> list:
    """Handles the owner's email replies. Returns [(sender, what they wrote, summary)]."""
    results = []
    if not replies.owner_emails():
        print("OWNER_EMAILS is not set, so replies are not checked.")
        return results
    try:
        conn, found = replies.fetch_owner_replies(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        print(f"Checked replies: {len(found)} new")
    except Exception as e:
        print(f"Could not read replies: {e}")
        return [("", "", f"- Couldn't check your replies today ({e}). They'll be read tomorrow.")]
    for imap_id, sender, _subject, body in found:
        try:
            summary = asyncio.run(run_agent(REPLY_PROMPT.format(body=body))).strip()
            replies.mark_done(conn, imap_id)
        except Exception as e:
            summary = f"- Couldn't handle this one yet ({e}). It will be tried again tomorrow."
        results.append((sender, body, summary or "- No changes needed."))
        print(f"Handled reply from {sender}")
    if conn:
        conn.logout()
    return results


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
def card(name: str, details: str, phone: str, draft: str, extra: str = "", text_name: str = "") -> str:
    first = html.escape((text_name or name).split(" ")[0]) if (text_name or name) else "them"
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
      <div style="background:#f5f5f5;border-radius:8px;padding:10px;font-size:15px;white-space:pre-wrap;">{html.escape(draft)}</div>
      {button}{extra}
    </div>"""


def changes_box(handled: list) -> str:
    """'✓ Changes I made' box for the top of the email."""
    if not handled:
        return ""
    items = []
    for _sender, said, summary in handled:
        quote_ = html.escape(said[:160] + ("…" if len(said) > 160 else ""))
        lines = "".join(f"<li>{html.escape(ln.lstrip('- ').strip())}</li>"
                        for ln in summary.splitlines() if ln.strip())
        items.append(
            (f'<div style="color:#555;font-style:italic;margin-top:8px;">You said: "{quote_}"</div>' if said else "")
            + f'<ul style="margin:4px 0 0 18px;padding:0;">{lines}</ul>')
    return ('<div style="background:#eef7ee;border:1px solid #cfe8cf;border-radius:10px;'
            'padding:12px 14px;margin:12px 0;"><b>✓ Changes I made from your replies</b>'
            + "".join(items) + "</div>")


def help_footer() -> str:
    rows = "".join(
        f'<tr><td style="padding:4px 10px 4px 0;vertical-align:top;white-space:nowrap;">'
        f'<b>{html.escape(what)}</b></td><td style="padding:4px 0;color:#444;">'
        f'"{html.escape(example)}"</td></tr>' for what, example in HELP_ITEMS)
    return ('<div style="margin-top:28px;padding-top:14px;border-top:1px solid #ddd;font-size:14px;">'
            '<b>💬 Reply to this email to change things</b>'
            '<div style="color:#666;margin:4px 0 8px;">Write in plain words. '
            'Replies are checked every hour from 8am to 8pm, and you\'ll get a '
            'confirmation email listing what changed.</div>'
            f'<table style="border-collapse:collapse;">{rows}</table></div>')


def page(title: str, subtitle: str, body: str, top: str = "", footer: str = "") -> str:
    return f"""<html><body style="font-family:-apple-system,Helvetica,Arial,sans-serif;
        max-width:520px;margin:auto;padding:12px;">
        <h2 style="margin-bottom:2px;">{title}</h2>
        <div style="color:#666;margin-bottom:8px;">{subtitle}</div>
        {top}{body}{footer}</body></html>"""


def group_section(groups: list, drafts: dict) -> str:
    """'Open spots in next week's groups': one block per group, fillers below."""
    groups = [g for g in groups if g.get("fillers") or g.get("regulars_not_booked") or g.get("new_to_group")]
    if not groups:
        return ""
    out = ['<h3 style="margin:22px 0 2px;">📣 Open spots in upcoming groups</h3>'
           '<div style="color:#666;font-size:14px;">Recurring groups that still have room, '
           'with players who\'ve done that group before (not regulars) for any spots '
           'not held for unbooked regulars.</div>']
    for g in groups:
        size = (f'{g["booked"]} booked of {g["capacity"]}' if g["capacity_source"] == "acuity"
                else f'{g["booked"]} booked, usually {g["capacity"]}')
        coach = f' · {html.escape(g["coach"])}' if g.get("coach") else ""
        out.append(
            f'<div style="margin:16px 0 4px;padding:10px 12px;background:#f3f6ff;border-radius:8px;">'
            f'<b>{html.escape(g["day"])} · {html.escape(g["time"])}</b><br>'
            f'{html.escape(g["session_type"])}{coach}<br>'
            f'<span style="color:#1a73e8;font-weight:bold;">{g["open_spots"]} open</span> · {size}'
            + (f' · {g["open_spots"] - g["spots_for_fillers"]} held for regulars'
               if g["open_spots"] > g["spots_for_fillers"] else "")
            + (f'<br><span style="color:#666;font-size:13px;">Regulars not booked yet (see top): '
               f'{html.escape(", ".join(g["regulars_not_booked"]))}</span>'
               if g.get("regulars_not_booked") else "")
            + '</div>')
        for f in g["fillers"]:
            n = f["times_in_this_group"]
            details = (f'Came to this group {n} time{"s" if n != 1 else ""} · '
                       f'{f["times_in_this_session_type"]} {html.escape(g["session_type"])} total · '
                       f'last came {date.fromisoformat(f["last_visit"]).strftime("%b %d")}'
                       + (f' · free that day: {html.escape(f["available_that_day"])}'
                          if f.get("available_that_day") else ""))
            out.append(card(f["name"], details, f["phone"], drafts.get(str(f["id"]), "")))
        if g.get("new_to_group"):
            prof = g.get("profile", {})
            out.append('<div style="margin:10px 0 2px;color:#444;font-size:14px;"><b>🆕 Could try this '
                       'group for the first time</b> · from the master Sheet, for spots still open '
                       f'(group is born {html.escape(str(prof.get("birth_years", "")))}'
                       f'{" · " + html.escape(prof["rating"]) if prof.get("rating") else ""})</div>')
            for n in g["new_to_group"]:
                bits = [f'Born {n["birth_year"]}' + (" (playing up)" if n["plays_up"] else "")]
                if n["rating"]:
                    bits.append(html.escape(n["rating"]))
                if n["waitlisted"]:
                    bits.append("on the Wait List")
                if n.get("teammates_in_group"):
                    t = n["teammates_in_group"]
                    bits.append(f'same club as {t} player{"s" if t != 1 else ""} in this group')
                if n["available_that_day"]:
                    bits.append(f'free that day: {html.escape(n["available_that_day"])}')
                out.append(card(n["name"], " · ".join(bits), n["phone"], drafts.get(str(n["id"]), "")))
    return "".join(out)


def build_winback(data: dict, drafts: dict, handled: list = None):
    handled = handled or []
    rules = data.get("rules", {})
    total = (sum(len(data.get(key, [])) for key, _, _ in SECTIONS)
             + sum(len(g["fillers"]) + len(g.get("new_to_group", [])) for g in data.get("group_openings", [])))
    today = date.today().strftime("%A, %B %d")
    email_title = html.escape(str(rules.get("email_title") or "Who to text today"))
    top, footer = changes_box(handled), help_footer()
    if total == 0:
        return f"{email_title}: nobody today", page(
            email_title, today, "<p>Everyone's on track. Nobody needs a text today.</p>", top, footer)

    parts = []
    for key, title, why in SECTIONS:
        if key == "first_time_campers":           # groups go right after the regulars
            parts.append(group_section(data.get("group_openings", []), drafts))
        people = data.get(key, [])
        if not people:
            continue
        try:
            why = why.format(**rules)
        except (KeyError, IndexError):
            pass
        parts.append(
            f'<h3 style="margin:22px 0 2px;">{title} ({len(people)})</h3>'
            f'<div style="color:#666;font-size:14px;">{html.escape(why)}</div>')
        for p in people:
            n = p["total_past_visits"]
            if key == "weekly_regulars" and p.get("usual_slot"):
                details = (f'Usually {html.escape(p["usual_slot"])} · '
                           f'{html.escape(p.get("usual_session_type", ""))} · '
                           f'last came {p["days_since_last_visit"]} days ago')
                parts.append(card(p["name"], details, p["phone"], drafts.get(str(p["id"]), "")))
                continue
            if key in ("first_time_campers", "recent_campers") and p.get("camp_type"):
                extra = ("first time with you" if key == "first_time_campers"
                         else f'{n} other visit{"s" if n != 1 else ""}')
                details = (f'{html.escape(p["camp_type"])} · last came '
                           f'{p["days_since_last_visit"]} days ago · {extra}')
                parts.append(card(p["name"], details, p["phone"], drafts.get(str(p["id"]), "")))
                continue
            details = (f'{n} visit{"s" if n != 1 else ""} · last came '
                       f'{p["days_since_last_visit"]} days ago · '
                       f'{html.escape(p["last_session_type"])}')
            parts.append(card(p["name"], details, p["phone"],
                              drafts.get(str(p["id"]), "")))
    return (f"{email_title}: {total} player{'s' if total != 1 else ''}",
            page(email_title, today, "".join(parts), top, footer))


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
def log_sent(data: dict) -> None:
    """Records who was in today's email, for the cooldown."""
    if not os.getenv("SHEET_ID"):
        return
    try:
        from digest_agent import sheet as S
        people = [(p["name"], p["phone"], title) for key, title, _ in SECTIONS
                  for p in data.get(key, [])]
        people += [(f["name"], f["phone"], f'📣 Group filler: {g["session_type"]} {g["day"]}')
                   for g in data.get("group_openings", []) for f in g["fillers"]]
        people += [(n["name"], n["phone"], f'🆕 New to group: {g["session_type"]} {g["day"]}')
                   for g in data.get("group_openings", []) for n in g.get("new_to_group", [])]
        S.log_contacts(S.open_sheet(), people)
    except Exception as e:
        print(f"Could not update the Contact Log: {e or type(e).__name__}")


# ---------------------------------------------------------------------------
# New Player Interest Form email
# ---------------------------------------------------------------------------
INTEREST_PROMPT = (
    "Build today's New Player Interest Form drafts. Call get_interest_signups "
    "with status 'actionable'. Write one text to the parent for every person in "
    "new_signups and follow_ups. " + JSON_RULES
)


def mark_link(key: str, field: str) -> str:
    from digest_agent import interest as I
    base = os.getenv("CHAT_BASE_URL", "").rstrip("/")
    sig = I.sign(key, field)
    if not (base and sig):
        return ""
    return f"{base}/mark?k={quote(key)}&f={field}&s={sig}"


def interest_card(p: dict, draft: str, field: str, label: str, details: str) -> str:
    link = mark_link(p["id"], field)
    extra = (f'<a href="{link}" style="display:inline-block;margin:10px 0 0 8px;background:#fff;'
             f'color:#1a73e8;border:1px solid #1a73e8;text-decoration:none;padding:9px 14px;'
             f'border-radius:8px;font-weight:bold;">✓ {label}</a>') if link else ""
    return card(p["player"], details, p["phone"], draft, extra=extra, text_name=p.get("parent") or p["player"])


def sync_interest_scheduled() -> list:
    """Ticks 'Scheduled?' for families who booked in Acuity. Returns who."""
    from digest_agent import interest as I
    from digest_agent.agent import load_appointments, match_bookings
    ws, cols, responses = I.load_responses()
    bookings = match_bookings(responses, load_appointments())
    master = None
    if os.getenv("SHEET_ID"):
        from digest_agent import sheet as S
        master = S.open_sheet()
    newly = []
    for r in responses:
        booked = bookings.get(r["key"], [])
        if booked and not r["scheduled"] and "scheduled" in cols:
            I.set_flag(ws, cols, r, "scheduled", by="agent (booked in Acuity)", master_sh=master)
            first = booked[0][0]
            if master:
                I.track(master, r, "scheduled", first_session=first.date().isoformat())
            newly.append({"player": r["player"], "parent": r["parent"],
                          "first_session": first.strftime("%a %b %d, %I:%M %p").replace(" 0", " "),
                          "session_type": booked[0][1]})
    return newly


def build_interest_email(rep: dict, drafts: dict, newly: list):
    from html import escape
    sm = rep["summary"]
    today = date.today().strftime("%A, %B %d")
    stats = (f'<div style="display:flex;flex-wrap:wrap;gap:8px;margin:10px 0 4px;">' + "".join(
        f'<div style="flex:1;min-width:90px;background:#f3f6ff;border-radius:8px;padding:8px 10px;">'
        f'<div style="font-size:20px;font-weight:bold;">{v}</div><div style="color:#555;font-size:12px;">{k}</div></div>'
        for k, v in [("sign-ups", sm["total_signups"]), ("to contact", sm["not_contacted_yet"]),
                     ("waiting to hear back", sm["contacted_waiting"]), ("follow-ups due", sm["follow_ups_due"]),
                     ("scheduled", f'{sm["scheduled"]} ({sm["scheduled_percent"]}%)')]) + "</div>")
    parts = [stats]
    if newly:
        parts.append('<h3 style="margin:22px 0 2px;">✅ Newly scheduled</h3>'
                     '<div style="color:#666;font-size:14px;">Booked in Acuity, so I ticked '
                     '"Scheduled?" on the form for you.</div><ul style="margin:6px 0 0 18px;padding:0;">'
                     + "".join(f'<li><b>{escape(n["player"])}</b>: {escape(n["session_type"])}, '
                               f'{escape(n["first_session"])}</li>' for n in newly) + "</ul>")
    if rep["new_signups"]:
        parts.append(f'<h3 style="margin:22px 0 2px;">🆕 New sign-ups to contact ({len(rep["new_signups"])})</h3>'
                     '<div style="color:#666;font-size:14px;">Filled out the form, not contacted yet. '
                     'Text the parent, then tap "Mark contacted".</div>')
        for p in rep["new_signups"]:
            bits = [f'Parent: {escape(p["parent"])}' if p["parent"] else "",
                    f'born {escape(p["birth_year"])}' if p["birth_year"] else "",
                    escape(p["team"] or p["club"]),
                    ("signed up today" if p["days_since_submitted"] == 0 else
                     f'signed up {p["days_since_submitted"]} day{"s" if p["days_since_submitted"] != 1 else ""} ago')
                    if p["days_since_submitted"] is not None else ""]
            details = " · ".join(b for b in bits if b)
            if p["goals"]:
                details += f'<br><i>Goals: {escape(p["goals"][:140])}</i>'
            parts.append(interest_card(p, drafts.get(p["id"], ""), "contacted", "Mark contacted", details))
    if rep["follow_ups"]:
        parts.append(f'<h3 style="margin:22px 0 2px;">⏰ Time to follow up ({len(rep["follow_ups"])})</h3>'
                     f'<div style="color:#666;font-size:14px;">Contacted {sm["follow_up_days"]}+ days ago and '
                     'not booked yet. Text again, then tap "Mark followed up".</div>')
        for p in rep["follow_ups"]:
            details = (f'Parent: {escape(p["parent"])} · contacted {p["days_since_contacted"]} days ago'
                       if p["parent"] else f'contacted {p["days_since_contacted"]} days ago')
            parts.append(interest_card(p, drafts.get(p["id"], ""), "follow_up", "Mark followed up", details))
    if not (newly or rep["new_signups"] or rep["follow_ups"]):
        parts.append("<p>Nothing new today. Everyone is contacted or waiting to hear back.</p>")
    count = len(rep["new_signups"]) + len(rep["follow_ups"])
    subject = f"New player interest form updates: {count} to text" + (f", {len(newly)} newly scheduled" if newly else "")
    return subject, page("New player interest form updates", today, "".join(parts), "", help_footer())


def run_interest_email(preview: bool = False) -> None:
    from digest_agent.agent import get_interest_signups
    newly = [] if preview else sync_interest_scheduled()
    rep = get_interest_signups("actionable")
    if "error" in rep:
        sys.exit(f"Interest form problem: {rep['error']}")
    people = rep["new_signups"] + rep["follow_ups"]
    drafts = parse_drafts(asyncio.run(run_agent(INTEREST_PROMPT))) if people else {}
    subject, body = build_interest_email(rep, drafts, newly)
    if preview:
        subject = "[PREVIEW] " + subject
    send_email(subject, body)
    print(f"Sent '{subject}' to {', '.join(DIGEST_TO)}")


def confirm_replies() -> None:
    """Hourly: handle new replies and email a short confirmation."""
    handled = process_replies()
    if not handled:
        print("No new replies.")
        return
    when = date.today().strftime("%A, %B %d")
    send_email("✓ Got it: changes from your reply",
               page("Got it", when, "", changes_box(handled), help_footer()))
    print(f"Sent confirmation for {len(handled)} reply(ies)")


def main() -> None:
    mode = sys.argv[1] if len(sys.argv) > 1 else "winback"
    if mode == "replies":
        return confirm_replies()
    if mode in ("interest", "interest-preview"):
        return run_interest_email(preview=mode == "interest-preview")
    preview = mode == "preview"
    if preview:
        mode = "winback"
    if mode not in PROMPTS:
        sys.exit("Usage: python run_digest.py [winback|preview|interest|interest-preview|replies|sessions]")

    # 1. Act on the owner's replies first, so today's email follows them.
    handled = process_replies() if mode == "winback" and not preview else []

    # 2. The data comes straight from the code (names, phones, dates).
    data = get_win_back_list() if mode == "winback" else get_upcoming_sessions(1)
    if "error" in data:
        sys.exit(f"Acuity problem: {data['error']}")

    # 3. The agent writes the texts.
    drafts = parse_drafts(asyncio.run(run_agent(PROMPTS[mode])))

    if mode == "winback":
        subject, html_body = build_winback(data, drafts, handled)
        if preview:
            subject = "[PREVIEW] " + subject
    else:
        subject, html_body = build_sessions(data, drafts)
    send_email(subject, html_body)
    print(f"Sent '{subject}' to {', '.join(DIGEST_TO)}")

    # 4. Remember who was suggested, so they aren't repeated tomorrow.
    if mode == "winback" and not preview:
        log_sent(data)
    elif preview:
        print("Preview: nobody was recorded in the Contact Log.")


if __name__ == "__main__":
    main()
