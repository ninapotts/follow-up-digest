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

# Win-back rules now live in the "Settings" tab of the master Sheet
# (defaults in digest_agent/sheet.py, SETTINGS).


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
def load_rules():
    """Settings, Do Not Contact list and contact history from the master
    Google Sheet. If the Sheet isn't set up or can't be reached, the
    built-in defaults are used and nobody is skipped."""
    from digest_agent import sheet as S
    rules = {k: v[0] for k, v in S.SETTINGS.items()}
    dnc, history, msg_rules, note = [], [], [], ""
    if os.getenv("SHEET_ID"):
        try:
            sh = S.open_sheet()
            rules = S.get_settings(sh)
            dnc = S.dnc_list(sh)
            history = S.contact_history(sh)
            msg_rules = [{k: r[k] for k in ("rule", "applies_to")} for r in S.rules_list(sh)]
        except Exception as e:
            note = f"Could not read the Sheet, used default settings: {e}"
    return rules, dnc, history, msg_rules, note


def get_win_back_list() -> dict:
    """Finds players to reach out to, already sorted into three priority
    sections, using the owner's settings from the Sheet. Nobody with an
    upcoming booking, nobody on the Do Not Contact list, nobody contacted
    recently (cooldown), and nobody gone too long is ever included.

    Returns:
        A dict with three lists, in priority order:
        - "regulars_slipping": regulars who stopped booking.
        - "new_players": came once or twice and haven't booked again.
        - "been_a_while": gone a long time, but not too long.
        Each person has id, name, phone, last_visit, days_since_last_visit,
        last_session_type and total_past_visits. Also "rules" (the settings
        used). Or a dict with "error" if Acuity failed.
    """
    from digest_agent import sheet as S
    try:
        clients = load_clients()
    except Exception as e:
        return friendly_error(e)
    r, dnc, history, msg_rules, note = load_rules()
    today = date.today()

    def skipped(name: str, phone: str, last_visit: date) -> bool:
        if any(S.names_match(d["player"], name) for d in dnc):
            return True
        ph = S.norm_phone(phone)
        mine = [h for h in history
                if (ph and h["phone"] == ph) or S.names_match(h["player"], name)]
        cutoff = (today - timedelta(days=r["cooldown_days"])).isoformat()
        if any(h["date"] >= cutoff for h in mine):
            return True                              # contacted recently
        since_visit = [h for h in mine if h["date"] > last_visit.isoformat()]
        return len(since_visit) >= r["max_reminders"]  # reminded enough already

    sections = {"regulars_slipping": [], "new_players": [], "been_a_while": []}
    for c in clients.values():
        if c["upcoming"] or not c["past"]:
            continue
        last_date, last_type = max(c["past"])
        days = (today - last_date).days
        visits = len(c["past"])
        if days > r["max_days_since_last"] or skipped(c["name"], c["phone"], last_date):
            continue
        person = {
            "id": c["id"], "name": c["name"], "phone": c["phone"],
            "last_visit": last_date.isoformat(), "days_since_last_visit": days,
            "last_session_type": last_type, "total_past_visits": visits,
        }
        if days > r["regular_max_days"]:
            sections["been_a_while"].append(person)
        elif visits >= r["regular_min_visits"] and days >= r["regular_min_days"]:
            sections["regulars_slipping"].append(person)
        elif visits < r["regular_min_visits"] and r["new_min_days"] <= days <= r["new_max_days"]:
            sections["new_players"].append(person)

    sections["regulars_slipping"].sort(key=lambda p: (-p["total_past_visits"], p["days_since_last_visit"]))
    sections["new_players"].sort(key=lambda p: p["days_since_last_visit"])
    sections["been_a_while"].sort(key=lambda p: (-p["total_past_visits"], p["days_since_last_visit"]))
    limits = {"regulars_slipping": r["limit_regulars"], "new_players": r["limit_new"],
              "been_a_while": r["limit_while"]}
    out = {name: people[:limits[name]] for name, people in sections.items()}
    out["rules"] = r
    out["message_rules"] = msg_rules
    out["today"] = today.strftime("%A")
    if note:
        out["note"] = note
    return out


# ---------------------------------------------------------------------------
# MESSAGE RULES TOOLS
# ---------------------------------------------------------------------------
def add_message_rule(rule: str, applies_to: str = "all", until: str = "") -> dict:
    """Saves a rule for how texts should be written, when the owner asks for
    a change in wording, tone, greetings or what to mention.

    Args:
        rule: The rule as a clear instruction, e.g. "Start with 'Hope you had
            a good weekend'", "Never say 'miss you'", "Mention winter camp
            Dec 22-24".
        applies_to: "all", a weekday ("monday" ... "sunday"), or a section
            ("regulars_slipping", "new_players", "been_a_while").
        until: Optional last date "YYYY-MM-DD" (e.g. for a camp that ends).
    """
    from digest_agent import sheet as S
    try:
        return S.rule_add(S.open_sheet(), rule, applies_to, until, by="agent (owner request)")
    except Exception as e:
        return {"error": str(e)}


def remove_message_rule(text: str) -> dict:
    """Removes message rules containing the given words, when the owner asks
    to stop doing something.

    Args:
        text: A few words from the rule, e.g. "winter camp".
    """
    from digest_agent import sheet as S
    try:
        return S.rule_remove(S.open_sheet(), text, by="agent (owner request)")
    except Exception as e:
        return {"error": str(e)}


def show_message_rules() -> dict:
    """Lists all message rules (including weekday rules for other days)."""
    from digest_agent import sheet as S
    try:
        ws = S.rules_ws(S.open_sheet())
        return {"message_rules": [{"rule": r[0], "applies_to": r[1] if len(r) > 1 else "all",
                                   "until": r[2] if len(r) > 2 else ""}
                                  for r in ws.get_all_values()[1:] if r and r[0].strip()]}
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# DO NOT CONTACT AND SETTINGS TOOLS
# ---------------------------------------------------------------------------
def add_to_do_not_contact(name: str, reason: str, until: str = "") -> dict:
    """Stops a player from appearing in the win-back email, forever or until
    a date. Use when the owner says to skip, stop texting, or pause someone
    (moved away, injured, quit, traveling).

    Args:
        name: The player's full name.
        reason: Short reason in the owner's words, e.g. "moved away".
        until: Optional date "YYYY-MM-DD" when they can come back on the
            list (e.g. injured until March -> "2027-03-01"). Blank = always.
    """
    from digest_agent import sheet as S
    try:
        return S.dnc_add(S.open_sheet(), name, reason, until, by="agent (owner request)")
    except Exception as e:
        return {"error": str(e)}


def remove_from_do_not_contact(name: str) -> dict:
    """Puts a player back on the list of people who can be contacted.

    Args:
        name: The player's full name.
    """
    from digest_agent import sheet as S
    try:
        return S.dnc_remove(S.open_sheet(), name, by="agent (owner request)")
    except Exception as e:
        return {"error": str(e)}


def show_do_not_contact() -> dict:
    """Lists everyone currently on the Do Not Contact list, with reasons."""
    from digest_agent import sheet as S
    try:
        return {"do_not_contact": S.dnc_list(S.open_sheet())}
    except Exception as e:
        return {"error": str(e)}


def show_settings() -> dict:
    """Shows the current digest settings and what each one means."""
    from digest_agent import sheet as S
    try:
        current = S.get_settings(S.open_sheet())
    except Exception as e:
        return {"error": str(e)}
    return {k: {"value": current[k], "meaning": S.SETTINGS[k][1]} for k in S.SETTINGS}


def update_setting(setting: str, value: str) -> dict:
    """Changes one digest setting when the owner asks, e.g. "wait 3 weeks
    before regulars count as slipping" -> regular_min_days = 21, or "only 3
    people per section" -> limit_regulars, limit_new and limit_while = 3
    (one call each). Call show_settings first if unsure which setting fits.

    Args:
        setting: One of: regular_min_visits, regular_min_days,
            regular_max_days, new_min_days, new_max_days,
            max_days_since_last, limit_regulars, limit_new, limit_while,
            cooldown_days, max_reminders, sign_off.
        value: The new value (a number for everything except sign_off).
    """
    from digest_agent import sheet as S
    try:
        return S.set_setting(S.open_sheet(), setting.strip(), value, by="agent (owner request)")
    except Exception as e:
        return {"error": str(e)}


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
        "MESSAGE RULES: get_win_back_list returns message_rules, the owner's own "
        "rules for wording. Follow every one exactly. A rule whose applies_to is "
        "'all' or today's weekday applies to every text; a rule for a section "
        "(regulars_slipping, new_players, been_a_while) applies only to texts in "
        "that section. The owner's rules win over the general style above.\n\n"
        "SIGN-OFF: get_win_back_list returns rules.sign_off; if it is not blank, "
        "end every text with it.\n\n"
        "OWNER REPLIES: when given a reply the owner wrote to the daily email, do "
        "what it asks with your tools: skip or pause someone -> "
        "add_to_do_not_contact (turn 'until March' into a YYYY-MM-DD date in the "
        "future); bring someone back -> remove_from_do_not_contact; change how the "
        "email works -> update_setting (check show_settings if unsure); change the "
        "wording, tone, greetings or what texts mention -> add_message_rule (or "
        "remove_message_rule to stop one; show_message_rules to list them); change a "
        "player's details or notes -> update_player; questions -> answer them with "
        "find_player, show_settings or show_do_not_contact. Never change anything "
        "the owner did not ask for. If something needs a feature you do not have, "
        "say it was passed on to Nina as a feature request.\n\n"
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
           find_player, update_player, add_to_do_not_contact,
           remove_from_do_not_contact, show_do_not_contact, show_settings,
           update_setting, add_message_rule, remove_message_rule,
           show_message_rules],
)
