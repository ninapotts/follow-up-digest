import os
from datetime import date, timedelta
from typing import Optional

import requests
from google.adk.agents import Agent

# ---------------------------------------------------------------------------
# SETTINGS
# ---------------------------------------------------------------------------
ACUITY_USER_ID = os.getenv("ACUITY_USER_ID")
ACUITY_API_KEY = os.getenv("ACUITY_API_KEY")
ACUITY_BASE_URL = "https://acuityscheduling.com/api/v1"

# How far back to look for past appointments, and how far ahead for
# upcoming ones. Bigger numbers = more history, slightly slower.
LOOKBACK_DAYS = 365
LOOKAHEAD_DAYS = 180

# Acuity is asked for appointments one chunk of days at a time, so busy
# months never hit the per-request limit.
CHUNK_DAYS = 30
MAX_PER_REQUEST = 1000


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


def fetch_appointments() -> list:
    """Gets all non-canceled appointments in the lookback/lookahead window."""
    start = date.today() - timedelta(days=LOOKBACK_DAYS)
    end = date.today() + timedelta(days=LOOKAHEAD_DAYS)
    appointments = []
    seen_ids = set()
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


def appt_date(appt: dict) -> Optional[date]:
    """Reads the date from Acuity's 'datetime' field, e.g. 2026-12-03T10:00:00-0800."""
    text = (appt.get("datetime") or "")[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def load_clients() -> dict:
    """Builds one summary per client from the Acuity appointments."""
    clients = {}
    today = date.today()
    for appt in fetch_appointments():
        key = client_key(appt)
        when = appt_date(appt)
        if not key or not when:
            continue
        c = clients.setdefault(key, {
            "name": f'{appt.get("firstName", "")} {appt.get("lastName", "")}'.strip(),
            "phone": (appt.get("phone") or "").strip(),
            "past": [],
            "upcoming": [],
        })
        bucket = "upcoming" if when > today else "past"
        c[bucket].append((when, (appt.get("type") or "").strip()))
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
def get_lapsed_clients(min_days_since_last: int = 14, min_past_visits: int = 1) -> dict:
    """Finds clients who have trained before but have nothing booked now.

    A client counts as lapsed when their most recent past appointment was at
    least `min_days_since_last` days ago AND they have no upcoming appointment.

    Args:
        min_days_since_last: Days since their last appointment before they
            count as lapsed.
        min_past_visits: Only include clients with at least this many past
            appointments (use 2 or more to focus on regulars).

    Returns:
        A dict with "clients": lapsed clients, longest gap first, each with
        name, phone, last visit date, days since last visit, last session
        type, and total past visits. Or a dict with "error" if Acuity failed.
    """
    try:
        clients = load_clients()
    except Exception as e:
        return friendly_error(e)

    results = []
    for c in clients.values():
        if c["upcoming"] or len(c["past"]) < min_past_visits:
            continue
        last_date, last_type = max(c["past"])
        days = (date.today() - last_date).days
        if days < min_days_since_last:
            continue
        results.append({
            "name": c["name"],
            "phone": c["phone"],
            "last_visit": last_date.isoformat(),
            "days_since_last_visit": days,
            "last_session_type": last_type,
            "total_past_visits": len(c["past"]),
        })
    results.sort(key=lambda r: r["days_since_last_visit"], reverse=True)
    return {"clients": results}


def get_booking_summary() -> dict:
    """Gives a quick overview of the Acuity data: how many clients, how many
    have something upcoming, and the date range covered. Use this when asked
    for an overview or to check that the connection and data work."""
    try:
        me = acuity_get("/me")
        clients = load_clients()
    except Exception as e:
        return friendly_error(e)

    all_dates = [d for c in clients.values() for d, _ in c["past"] + c["upcoming"]]
    return {
        "business": me.get("name"),
        "total_clients": len(clients),
        "clients_with_upcoming": sum(1 for c in clients.values() if c["upcoming"]),
        "earliest_appointment": min(all_dates).isoformat() if all_dates else None,
        "latest_appointment": max(all_dates).isoformat() if all_dates else None,
        "looking_back_days": LOOKBACK_DAYS,
    }


root_agent = Agent(
    name="digest_agent",
    model="gemini-3.5-flash-lite",
    instruction=(
        "You help a small sports training business owner bring back players "
        "who used to train with him but have nothing booked right now.\n\n"
        "When asked for the digest or who to reach out to:\n"
        "1. Call get_lapsed_clients (min_days_since_last=14 unless told otherwise).\n"
        "2. For each person, write a short, friendly text he can send from his "
        "own phone. Use their first name, mention their last session type if "
        "it helps, and invite them to book their next session.\n"
        "3. Keep each text under 300 characters, casual and warm, no emojis, "
        "no prices, no guilt-tripping, and do not invent details.\n"
        "4. List each person as: name, days since last visit, total visits, "
        "phone, then the draft text.\n"
        "If nobody qualifies, say so. If a tool returns an error, explain it "
        "plainly instead of guessing.\n\n"
        "If asked for an overview or whether the data or Acuity connection "
        "works, call get_booking_summary."
    ),
    tools=[get_lapsed_clients, get_booking_summary],
)
