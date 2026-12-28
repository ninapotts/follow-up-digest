import os
from datetime import date, datetime, timedelta
from typing import Optional

import requests
from google.adk.agents import Agent

# ---------------------------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------------------------
ACUITY_USER_ID = os.getenv("ACUITY_USER_ID")
ACUITY_API_KEY = os.getenv("ACUITY_API_KEY")
ACUITY_BASE_URL = "https://acuityscheduling.com/api/v1"

LOOKBACK_DAYS = 365      # how much history to read
LOOKAHEAD_DAYS = 180     # how far ahead to look for upcoming bookings
CHUNK_DAYS = 30          # ask Acuity for this many days at a time
MAX_PER_REQUEST = 1000

# The owner's own calendar name in Acuity (each coach has a calendar).
# Sessions on this calendar get "see you tomorrow" texts; sessions with
# other coaches get "you've got a session with Coach ___" texts.
OWNER_CALENDAR = os.getenv("OWNER_CALENDAR", "").strip()

# Win-back rules (days = days since their last visit)
MAX_DAYS_SINCE_LAST = 100   # gone longer than this: never contact
REGULAR_MIN_VISITS = 3
REGULAR_MIN_DAYS, REGULAR_MAX_DAYS = 14, 45
NEW_MAX_VISITS = 2
NEW_MIN_DAYS, NEW_MAX_DAYS = 7, 45
WHILE_MIN_DAYS = 46         # "been a while" runs from here to MAX_DAYS_SINCE_LAST

# How many people per section, so the email stays short
SECTION_LIMITS = {"regulars_slipping": 5, "new_players": 4, "been_a_while": 3}


# ---------------------------------------------------------------------------
# ACUITY HELPERS (plain Python, not tools)
# ---------------------------------------------------------------------------
def acuity_get(path: str, params: Optional[dict] = None):
    """Calls the Acuity API with basic auth and returns the JSON response."""
    if not (ACUITY_USER_ID and ACUITY_API_KEY):
        raise RuntimeError("ACUITY_USER_ID or ACUITY_API_KEY missing from .env")
    response = requests.get(
        f"{ACUITY_BASE_URL}{path}",
        params=params or {},
        auth=(ACUITY_USER_ID, ACUITY_API_KEY),
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def fetch_appointments(start: date, end: date) -> list:
    """Gets all non-canceled appointments between two dates (inclusive)."""
    appointments, seen_ids = [], set()
    chunk_start = start
    while chunk_start <= end:
        chunk_end = min(chunk_start + timedelta(days=CHUNK_DAYS - 1), end)
        batch = acuity_get("/appointments", {
            "minDate": chunk_start.isoformat(),
            "maxDate": chunk_end.isoformat(),
            "max": MAX_PER_REQUEST,
        })
        for appt in batch:
            if appt.get("id") not in seen_ids:
                seen_ids.add(appt.get("id"))
                appointments.append(appt)
        chunk_start = chunk_end + timedelta(days=1)
    return appointments


def client_key(appt: dict) -> str:
    """Groups appointments by email, or by phone if there is no email."""
    email = (appt.get("email") or "").strip().lower()
    phone = "".join(ch for ch in (appt.get("phone") or "") if ch.isdigit())
    return email or phone


def appt_datetime(appt: dict) -> Optional[datetime]:
    """Reads Acuity's 'datetime' field, e.g. 2026-12-03T16:00:00-0800,
    as the business's local time."""
    try:
        return datetime.strptime((appt.get("datetime") or "")[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return None


def load_clients() -> dict:
    """Builds one summary per client from the Acuity appointments."""
    today = date.today()
    appts = fetch_appointments(today - timedelta(days=LOOKBACK_DAYS),
                               today + timedelta(days=LOOKAHEAD_DAYS))
    clients = {}
    for appt in appts:
        key, when = client_key(appt), appt_datetime(appt)
        if not key or not when:
            continue
        c = clients.setdefault(key, {
            "id": key,
            "name": f'{appt.get("firstName", "")} {appt.get("lastName", "")}'.strip(),
            "phone": (appt.get("phone") or "").strip(),
            "past": [],
            "upcoming": [],
        })
        bucket = "upcoming" if when.date() > today else "past"
        c[bucket].append((when.date(), (appt.get("type") or "").strip()))
    return clients


def friendly_error(e: Exception) -> dict:
    if isinstance(e, requests.HTTPError):
        code = e.response.status_code
        if code == 401:
            return {"error": "Acuity rejected the User ID / API key (401)."}
        if code == 403:
            return {"error": "Acuity plan does not include API access (403)."}
        return {"error": f"Acuity returned HTTP {code}."}
    return {"error": str(e)}


# ---------------------------------------------------------------------------
# TOOLS
# The code makes the yes/no decisions; the agent only writes the messages.
# ---------------------------------------------------------------------------
def get_win_back_list() -> dict:
    """Finds players to reach out to, already sorted into three priority
    sections. Nobody with an upcoming booking, and nobody gone more than
    100 days, is ever included.

    Returns:
        A dict with three lists, in priority order:
        - "regulars_slipping": 3+ visits, last came 14-45 days ago.
        - "new_players": 1-2 visits, last came 7-45 days ago.
        - "been_a_while": last came 46-100 days ago.
        Each person has id, name, phone, last_visit, days_since_last_visit,
        last_session_type and total_past_visits.
        Or a dict with "error" if Acuity failed.
    """
    try:
        clients = load_clients()
    except Exception as e:
        return friendly_error(e)

    sections = {"regulars_slipping": [], "new_players": [], "been_a_while": []}
    for c in clients.values():
        if c["upcoming"] or not c["past"]:
            continue
        last_date, last_type = max(c["past"])
        days = (date.today() - last_date).days
        visits = len(c["past"])
        if days > MAX_DAYS_SINCE_LAST:
            continue

        person = {
            "id": c["id"],
            "name": c["name"],
            "phone": c["phone"],
            "last_visit": last_date.isoformat(),
            "days_since_last_visit": days,
            "last_session_type": last_type,
            "total_past_visits": visits,
        }
        if days >= WHILE_MIN_DAYS:
            sections["been_a_while"].append(person)
        elif visits >= REGULAR_MIN_VISITS and REGULAR_MIN_DAYS <= days <= REGULAR_MAX_DAYS:
            sections["regulars_slipping"].append(person)
        elif visits <= NEW_MAX_VISITS and NEW_MIN_DAYS <= days <= NEW_MAX_DAYS:
            sections["new_players"].append(person)

    # Sort each section, then trim to its limit.
    sections["regulars_slipping"].sort(key=lambda p: (-p["total_past_visits"], p["days_since_last_visit"]))
    sections["new_players"].sort(key=lambda p: p["days_since_last_visit"])
    sections["been_a_while"].sort(key=lambda p: (-p["total_past_visits"], p["days_since_last_visit"]))
    return {name: people[:SECTION_LIMITS[name]] for name, people in sections.items()}


def get_upcoming_sessions(days_ahead: int = 1) -> dict:
    """Lists every booked session on one day, so the owner can send each
    player a personal reminder.

    Args:
        days_ahead: Which day to look at. 1 = tomorrow, 0 = today.

    Returns:
        A dict with "date" and "sessions": each session has id, name, phone,
        time (like "4:00 PM"), session_type, coach (the Acuity calendar name)
        and with_owner (True if the session is with the owner himself),
        sorted by time.
        Or a dict with "error" if Acuity failed.
    """
    day = date.today() + timedelta(days=days_ahead)
    try:
        appts = fetch_appointments(day, day)
    except Exception as e:
        return friendly_error(e)

    sessions = []
    for appt in appts:
        when = appt_datetime(appt)
        if not when or when.date() != day:
            continue
        sessions.append({
            "id": str(appt.get("id")),
            "name": f'{appt.get("firstName", "")} {appt.get("lastName", "")}'.strip(),
            "phone": (appt.get("phone") or "").strip(),
            "time": when.strftime("%I:%M %p").lstrip("0"),
            "sort_time": when.isoformat(),
            "session_type": (appt.get("type") or "").strip(),
            "coach": (appt.get("calendar") or "").strip(),
        })
        coach = sessions[-1]["coach"]
        sessions[-1]["with_owner"] = bool(
            OWNER_CALENDAR and OWNER_CALENDAR.lower() in coach.lower())
    sessions.sort(key=lambda s: s["sort_time"])
    for s in sessions:
        s.pop("sort_time")
    return {"date": day.strftime("%A, %B %d"), "sessions": sessions}


def get_booking_summary() -> dict:
    """Gives a quick overview of the Acuity data: how many clients, how many
    have something upcoming, and the date range covered. Use this when asked
    for an overview or to check that the connection and data work."""
    try:
        me = acuity_get("/me")
        calendars = acuity_get("/calendars")
        clients = load_clients()
    except Exception as e:
        return friendly_error(e)
    all_dates = [d for c in clients.values() for d, _ in c["past"] + c["upcoming"]]
    return {
        "business": me.get("name"),
        "coach_calendars": [c.get("name") for c in calendars],
        "owner_calendar_setting": OWNER_CALENDAR or "(not set)",
        "total_clients": len(clients),
        "clients_with_upcoming": sum(1 for c in clients.values() if c["upcoming"]),
        "earliest_appointment": min(all_dates).isoformat() if all_dates else None,
        "latest_appointment": max(all_dates).isoformat() if all_dates else None,
    }


# ---------------------------------------------------------------------------
# MASTER SHEET TOOLS (Google Sheet "Form Responses 1")
# ---------------------------------------------------------------------------
def find_player(name: str) -> dict:
    """Looks up a player in the master Google Sheet by name and returns
    everything on their row: birth year, classification, availability,
    team, coach, notes, goals, email, phone and so on.

    Args:
        name: The player's name, full or partial (e.g. "Jake Miller" or "Jake").

    Returns:
        {"player": {...}} for one match, {"matches": [names]} when several
        players match (ask which one), or {"error": ...}.
    """
    from digest_agent import sheet as S
    try:
        _, tab = S.master()
    except Exception as e:
        return {"error": f"Could not open the master Sheet: {e}"}
    rows = S.find_rows(tab, name)
    if not rows:
        return {"error": f"No player named '{name}' in the master Sheet."}
    if len(rows) > 1:
        return {"matches": [tab.get(tab.rows[r - 2], "Player Name") for r in rows]}
    return {"player": S.row_as_dict(tab, rows[0])}


def update_player(name: str, column: str, value: str) -> dict:
    """Changes one detail about a player in the master Google Sheet, for
    example their Classification, Coach Notes, availability or current team.
    Only use this when the owner clearly asked for the change.

    Args:
        name: The player's full name as it appears in the Sheet.
        column: Which column to change. Allowed: Classification, Coach,
            Coach Notes, Ideal Weekly Training Time, Available: MONDAY ...
            Available: FRIDAY, Training Type (Interest), Current Club,
            Current Team, Position(s), Birth Year, Email, Phone.
        value: The new value. For Coach Notes, include the old notes too
            unless the owner asked to replace them.

    Returns:
        What changed (old and new value), or {"error": ...} /
        {"matches": [...]} if the player is unclear.
    """
    from digest_agent import sheet as S
    allowed = {S.norm_header(c): c for c in S.EDITABLE_COLUMNS}
    if S.norm_header(column) not in allowed:
        return {"error": f"'{column}' can't be changed. Allowed: {', '.join(S.EDITABLE_COLUMNS)}"}
    try:
        sh, tab = S.master()
    except Exception as e:
        return {"error": f"Could not open the master Sheet: {e}"}
    if not tab.has(column):
        return {"error": f"The Sheet has no '{column}' column."}
    rows = S.find_rows(tab, name)
    if not rows:
        return {"error": f"No player named '{name}' in the master Sheet."}
    if len(rows) > 1:
        return {"matches": [tab.get(tab.rows[r - 2], "Player Name") for r in rows]}
    return S.update_cell(sh, tab, rows[0], column, value, by="agent (owner request)")


root_agent = Agent(
    name="digest_agent",
    model="gemini-3.5-flash-lite",
    instruction=(
        "You are the assistant to a soccer trainer who runs a small training "
        "business. You draft text messages he sends personally from his own "
        "phone. He dislikes anything that feels automated, so every text must "
        "sound like he typed it himself: short, warm, casual, first name only, "
        "one specific detail, no emojis, no prices, no marketing language, no "
        "guilt-tripping, never invent details that are not in the data, and "
        "under 300 characters.\n\n"
        "WIN-BACK DIGEST: call get_win_back_list. Write a text for every person, "
        "matched to their section:\n"
        "- regulars_slipping: they are regulars; casual, like a coach who "
        "noticed they have not been around; invite them back to training.\n"
        "- new_players: they only came once or twice; ask how they felt about "
        "their session and invite them to book the next one.\n"
        "- been_a_while: low pressure and friendly; let them know he would love "
        "to have them back whenever they are ready.\n"
        "Mention their last session type only if it sounds natural.\n\n"
        "SESSION REMINDERS: call get_upcoming_sessions (days_ahead=1 unless "
        "told otherwise). Write a short reminder for each session with the "
        "first name, the day (tomorrow or today), the time and the session "
        "type. Who the session is with matters:\n"
        "- with_owner is true: he is coaching it himself, so write in first "
        "person, like 'see you tomorrow at 5 for private training'.\n"
        "- with_owner is false: another coach is running it, so name them, "
        "like 'you've got private training tomorrow at 5 with Coach Alex'. "
        "Use the coach field: if it already starts with 'Coach', use it as "
        "written (never 'Coach Coach'); otherwise write 'Coach' plus their "
        "first name. Never say 'see you' "
        "or 'our session' for these.\n\n"
        "MASTER SHEET: to answer questions about a player (level, birth year, "
        "availability, team, notes), call find_player. To change something about "
        "a player, call update_player, but only when the owner clearly asked for "
        "that change. If a tool returns several matches, ask which player is meant "
        "instead of guessing. After a change, say what it was before and after.\n\n"
        "If a tool returns an error, explain it plainly instead of guessing. "
        "For an overview, a connection check, or a list of coaches, call "
        "get_booking_summary."
    ),
    tools=[get_win_back_list, get_upcoming_sessions, get_booking_summary,
           find_player, update_player],
)
