import os
import re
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


def load_appointments() -> list:
    today = date.today()
    return fetch_appointments(today - timedelta(days=LOOKBACK_DAYS),
                              today + timedelta(days=LOOKAHEAD_DAYS))


def fetch_classes(start: date, end: date) -> list:
    """Open spots for group sessions set up as Acuity 'classes'.
    Returns [] if his groups aren't classes or the lookup fails."""
    try:
        return acuity_get("/availability/classes", {
            "minDate": start.isoformat(), "maxDate": end.isoformat(),
            "includeUnavailable": "true"}) or []
    except Exception:
        return []


def load_clients(appts: Optional[list] = None) -> dict:
    """Builds one summary per client from the Acuity appointments."""
    today = date.today()
    if appts is None:
        appts = load_appointments()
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
            "past_times": [],
        })
        kind = (appt.get("type") or "").strip()
        bucket = "upcoming" if when.date() > today else "past"
        c[bucket].append((when.date(), kind))
        if bucket == "past":
            c["past_times"].append((when, kind))
            c.setdefault("locations", []).append((appt.get("location") or "").strip())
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
def when_text(d: date) -> str:
    """'today', 'tomorrow', 'this Thursday' or 'next Tuesday' (as he'd say it)."""
    days = (d - date.today()).days
    if days == 0:
        return "today"
    if days == 1:
        return "tomorrow"
    return f'{"this" if days < 7 else "next"} {d.strftime("%A")}'


def parent_lookup() -> dict:
    """Parent/guardian names from the interest form, by phone and player name.
    {} if the form isn't connected."""
    if not os.getenv("INTEREST_SHEET_ID"):
        return {}
    try:
        from digest_agent import interest as I
        from digest_agent import sheet as S
        _ws, _cols, responses = I.load_responses()
    except Exception:
        return {}
    out = {}
    for r in responses:
        if r["parent"]:
            ph = I.phone_digits(r["phone"])
            if ph:
                out[ph] = r["parent"]
            out["name:" + S.norm_name(r["player"])] = r["parent"]
    return out


def add_parent(person: dict, parents: dict, name_key: str = "name") -> None:
    from digest_agent import interest as I
    from digest_agent import sheet as S
    person["parent"] = (parents.get(I.phone_digits(person.get("phone", "")))
                        or parents.get("name:" + S.norm_name(person.get(name_key, ""))) or "")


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


SECTION_ORDER = ["weekly_regulars", "regulars_slipping", "first_time_campers",
                 "recent_campers", "new_players", "been_a_while"]


RATING_SCALE = ["C-", "C", "C+", "B-", "B", "B+", "A-", "A", "A+"]
NEGATIVE = {"no", "n", "none", "n/a", "na", "not available", "unavailable", "x"}


def rating_value(text: str):
    t = str(text or "").strip().upper().replace(" ", "")
    return RATING_SCALE.index(t) if t in RATING_SCALE else None


def gender_value(text: str) -> str:
    t = str(text or "").strip().lower()
    if t[:1] in ("m", "b"):
        return "M"
    if t[:1] in ("f", "g", "w"):
        return "F"
    return ""


def year_value(text: str):
    m = re.search(r"(19|20)\d\d", str(text or ""))
    return int(m.group(0)) if m else None


def club_value(club: str, team: str) -> str:
    """'Surf SC' / 'surf' -> 'surf'. Falls back to the first word of Current Team
    ('Surf U12 ECNL' -> 'surf'). Used only to rank, never to exclude."""
    text = (club or team or "").lower()
    words = re.findall(r"[a-z]+", text)
    stop = {"fc", "sc", "soccer", "club", "academy", "the", "u"}
    words = [w for w in words if w not in stop]
    return words[0] if words else ""


def load_roster() -> list:
    """Players from the master Sheet (Form Responses 1 + Wait List), with the
    details used to match them to groups. [] if the Sheet isn't available."""
    from digest_agent import sheet as S
    if not os.getenv("SHEET_ID"):
        return []
    try:
        sh, tab = S.master()
        tabs = [(tab, False)]
        wait = S.waitlist(sh)
        if wait:
            tabs.append((wait, True))
    except Exception:
        return []
    roster = []
    for t, waitlisted in tabs:
        for i, row in enumerate(t.rows, start=2):
            name = t.get(row, "Player Name")
            if not name:
                continue
            roster.append({
                "name": name,
                "email": S.norm_email(t.get(row, "Email")),
                "phone_raw": t.get(row, "Phone"),
                "phone": S.norm_phone(t.get(row, "Phone")),
                "gender": gender_value(t.get(row, "Gender")),
                "birth_year": year_value(t.get(row, "Birth Year")),
                "rating": rating_value(t.get(row, "Classification")),
                "rating_text": t.get(row, "Classification"),
                "interest": t.get(row, "Training Type (Interest)").lower(),
                "club": club_value(t.get(row, "Current Club"), t.get(row, "Current Team")),
                "club_text": t.get(row, "Current Club") or t.get(row, "Current Team"),
                "club_raw": t.get(row, "Current Club"),
                "team_raw": t.get(row, "Current Team"),
                "positions": t.get(row, "Position(s)"),
                "coach": t.get(row, "Coach"),
                "availability": {d: t.get(row, f"Available: {d.upper()}").strip()
                                 for d in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")},
                "waitlisted": waitlisted,
            })
    return roster


def suggest_new_to_group(group: dict, attendee_keys: set, all_slot_keys: set, roster: list,
                         r: dict, skip_ids: set, skip_person, booked_that_day: set) -> list:
    """Players from the Sheet who have never been in this group but fit it:
    same gender; born within the group's age range (rating close to the
    group's usual rating), or up to play_up_years younger than the group's
    youngest with a rating at least the group's usual rating."""
    from statistics import median
    from digest_agent import sheet as S

    def key_of(p):
        return p["email"] or p["phone"]

    def matches_key(p, keys):
        return (p["email"] and p["email"] in keys) or (p["phone"] and any(
            k.endswith(p["phone"]) for k in keys if k and k[-10:].isdigit()))

    # The group's usual gender, birth year and rating, from its attendees in the Sheet.
    members = [p for p in roster if matches_key(p, attendee_keys)]
    name_year = year_value(group["session_type"])
    name_gender = ""
    m = re.search(r"(19|20)\d\d\s*([BG])\b", group["session_type"], re.I)
    if m:
        name_gender = "M" if m.group(2).upper() == "B" else "F"
    genders = [p["gender"] for p in members if p["gender"]]
    years = [p["birth_year"] for p in members if p["birth_year"]]
    ratings = [p["rating"] for p in members if p["rating"] is not None]
    g_gender = name_gender or (max(set(genders), key=genders.count) if genders else "")
    # Age range: the year in the group's name, otherwise oldest to youngest attendee.
    if name_year:
        oldest = youngest = name_year
    elif years:
        oldest, youngest = min(years), max(years)
    else:
        oldest = youngest = None
    g_rating = int(round(median(ratings))) if ratings else None
    from collections import Counter as _C
    group_clubs = _C(p["club"] for p in members if p["club"])
    if not (g_gender and oldest):
        return []                      # can't tell who fits this group
    group["profile"] = {"gender": g_gender,
                        "birth_years": str(oldest) if oldest == youngest else f"{oldest}–{youngest}",
                        "rating": RATING_SCALE[g_rating] if g_rating is not None else ""}

    weekday = datetime.strptime(group["date"], "%Y-%m-%d").strftime("%A")
    picks = []
    for p in roster:
        k = key_of(p)
        if (p["gender"] != g_gender or not p["birth_year"] or matches_key(p, all_slot_keys)
                or (k and (k in skip_ids or k in booked_that_day))):
            continue
        if p["birth_year"] < oldest:
            continue                   # older than anyone in the group
        years_younger = max(0, p["birth_year"] - youngest)   # 0 = within the range
        if years_younger > r["play_up_years"]:
            continue                   # too young, even to play up
        if g_rating is not None:
            if p["rating"] is None:
                continue
            if years_younger == 0 and p["rating"] < g_rating - r["rating_tolerance"]:
                continue
            if years_younger > 0 and p["rating"] < g_rating:
                continue               # playing up needs at least the group's rating
        avail = p["availability"].get(weekday, "")
        if avail.lower() in NEGATIVE:
            continue
        if skip_person(p["name"], p["phone_raw"]):
            continue
        picks.append({
            "id": k or f"sheet:{p['name']}", "name": p["name"], "phone": p["phone_raw"],
            "birth_year": p["birth_year"], "rating": p["rating_text"],
            "plays_up": years_younger > 0, "waitlisted": p["waitlisted"],
            "available_that_day": avail, "interested_in_groups": "group" in p["interest"],
            "club": p["club_text"], "teammates_in_group": group_clubs.get(p["club"], 0) if p["club"] else 0,
        })
    # Wait list first, then free that day, then same club as players in the group,
    # then interested in groups, then rating.
    picks.sort(key=lambda x: (not x["waitlisted"], not bool(x["available_that_day"]),
                              -x["teammates_in_group"], not x["interested_in_groups"],
                              -(rating_value(x["rating"]) or -1)))
    spots_left = group["spots_for_fillers"] - len(group["fillers"])
    return picks[:max(0, min(r["limit_new_to_group"], spots_left))]


def find_group_openings(appts: list, r: dict, skip_ids: set, skip_person, roster=None,
                        target_dates: Optional[list] = None) -> list:
    """Recurring group sessions that still have room, with filler suggestions.
    Regulars of a group are never fillers. By default looks at the next
    occurrence of each group in the coming book_ahead_days; with target_dates,
    looks at those exact dates instead (today included)."""
    from collections import Counter, defaultdict
    from statistics import median
    today = date.today()
    words = [w.strip().lower() for w in str(r["group_keyword"]).split(",") if w.strip()]
    camp_words = [w.strip().lower() for w in str(r["camp_keyword"]).split(",") if w.strip()]

    def is_group(kind: str) -> bool:
        k = kind.lower()
        return any(w in k for w in words) and not any(w in k for w in camp_words)

    # Every group appointment, keyed by its weekly slot.
    slot_dates = defaultdict(lambda: defaultdict(list))   # slot -> date -> [appts]
    type_people = defaultdict(lambda: defaultdict(list))  # type -> client -> [dates]
    for a in appts:
        when, kind = appt_datetime(a), (a.get("type") or "").strip()
        if not when or not is_group(kind):
            continue
        slot = (kind, when.strftime("%A"), when.strftime("%H:%M"), (a.get("calendar") or "").strip())
        slot_dates[slot][when.date()].append(a)
        if when.date() <= today:
            type_people[kind][client_key(a)].append(when.date())

    window_start = today - timedelta(weeks=r["group_window_weeks"])
    soon = today + timedelta(days=r["book_ahead_days"])
    if target_dates:
        first_day, last_day = min(target_dates), max(target_dates)
    else:
        first_day, last_day = today + timedelta(days=1), soon
    classes = {}
    for c in fetch_classes(first_day, last_day):
        t = str(c.get("time") or "")[:16]   # 2027-01-05T17:00
        classes[((c.get("name") or "").strip(), t, (c.get("calendar") or "").strip())] = c

    openings = []
    for slot, by_date in slot_dates.items():
        kind, weekday, hhmm, coach = slot
        if target_dates:
            nxt = next((d for d in sorted(target_dates) if d.strftime("%A") == weekday), None)
        else:
            nxt = next((today + timedelta(days=i) for i in range(1, r["book_ahead_days"] + 1)
                        if (today + timedelta(days=i)).strftime("%A") == weekday), None)
        if not nxt or (not target_dates and nxt > soon):
            continue
        past = {d: v for d, v in by_date.items() if window_start < d <= today and d != nxt}
        if len({(today - d).days // 7 for d in past}) < r["group_min_weeks"]:
            continue                                   # not a recurring group
        booked = by_date.get(nxt, [])
        booked_keys = {client_key(a) for a in booked}
        cls = classes.get((kind, f"{nxt.isoformat()}T{hhmm}", coach))
        if cls and cls.get("slots"):
            capacity, open_spots, source = int(cls["slots"]), int(cls.get("slotsAvailable") or 0), "acuity"
        else:
            capacity = int(round(median(len(v) for v in past.values())))
            open_spots, source = max(0, capacity - len(booked)), "usual size"
        if open_spots <= 0:
            continue

        # Regulars of this slot (handled in the weekly regulars section)
        attendance = Counter(client_key(a) for v in past.values() for a in v)
        regulars = {k for k, n in attendance.items() if n >= r["weekly_min_weeks"]}
        names = {client_key(a): f'{a.get("firstName", "")} {a.get("lastName", "")}'.strip()
                 for v in by_date.values() for a in v}
        missing_regulars = sorted(names.get(k, "") for k in regulars - booked_keys)

        # Fillers: did this kind of group recently, not regulars, not booked that day
        cutoff = today - timedelta(days=r["filler_lookback_days"])
        all_slot_counts = Counter(client_key(a) for d, v in by_date.items() if d <= today for a in v)
        booked_that_day = {client_key(a) for a in appts
                           if (appt_datetime(a) or datetime.min).date() == nxt}
        candidates = []
        for key, dates in type_people[kind].items():
            recent = [d for d in dates if d >= cutoff]
            if (not recent or key in regulars or key in booked_that_day or key in skip_ids):
                continue
            sample = next(a for v in slot_dates.values() for vv in v.values() for a in vv
                          if client_key(a) == key)
            name = f'{sample.get("firstName", "")} {sample.get("lastName", "")}'.strip()
            phone = (sample.get("phone") or "").strip()
            if skip_person(name, phone):
                continue
            # Availability from the master Sheet, if we know it.
            avail = ""
            if roster and weekday in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
                from digest_agent import sheet as S
                em, ph = (sample.get("email") or "").strip().lower(), S.norm_phone(phone)
                entry = next((p for p in roster if (em and p["email"] == em) or (ph and p["phone"] == ph)
                              or S.norm_name(p["name"]) == S.norm_name(name)), None)
                avail = entry["availability"].get(weekday, "") if entry else ""
                if avail.lower() in NEGATIVE:
                    continue                    # said they can't do that day
            candidates.append({
                "id": key, "name": name, "phone": phone, "available_that_day": avail,
                "times_in_this_group": all_slot_counts.get(key, 0),
                "times_in_this_session_type": len(dates),
                "last_visit": max(dates).isoformat(),
            })
        # Free that day first, then most often in this exact group, this kind of group, most recent.
        candidates.sort(key=lambda p: (not bool(p["available_that_day"]), -p["times_in_this_group"],
                                       -p["times_in_this_session_type"],
                                       -date.fromisoformat(p["last_visit"]).toordinal()))
        # Spots the unbooked regulars would normally take are held for them.
        spots_for_fillers = max(0, open_spots - len(missing_regulars))
        fillers = candidates[:min(r["limit_fillers_per_group"], spots_for_fillers)]
        recent_attendees = {client_key(a) for v in past.values() for a in v}
        all_slot_keys = {client_key(a) for v in by_date.values() for a in v}
        openings.append({
            "_attendees": recent_attendees, "_all_keys": all_slot_keys,
            "_booked_that_day": booked_that_day,
            "group_id": f"{kind}|{nxt.isoformat()}|{hhmm}|{coach}",
            "session_type": kind, "date": nxt.isoformat(),
            "day": nxt.strftime("%A, %b %d"), "when": when_text(nxt),
            "location": Counter((a.get("location") or "").strip() for v in by_date.values()
                                for a in v if (a.get("location") or "").strip()).most_common(1)[0][0]
                        if any((a.get("location") or "").strip() for v in by_date.values() for a in v) else "",
            "time": datetime.strptime(hhmm, "%H:%M").strftime("%I:%M %p").lstrip("0"),
            "coach": coach, "booked": len(booked), "capacity": capacity,
            "open_spots": open_spots, "spots_for_fillers": spots_for_fillers,
            "capacity_source": source,
            "regulars_not_booked": missing_regulars, "fillers": fillers,
        })
    openings.sort(key=lambda g: (g["date"], -g["open_spots"]))
    # Each filler is suggested for one group only (the soonest one).
    used = set()
    for g in openings:
        g["fillers"] = [f for f in g["fillers"] if f["id"] not in used]
        used.update(f["id"] for f in g["fillers"])
    # Lowest priority: players new to the group, only for spots still open.
    for g in openings:
        g["new_to_group"] = []
        if roster:
            g["new_to_group"] = suggest_new_to_group(
                g, g["_attendees"], g["_all_keys"], roster, r, skip_ids | used,
                skip_person, g["_booked_that_day"])
            used.update(x["id"] for x in g["new_to_group"])
    for g in openings:
        for k in ("_attendees", "_all_keys", "_booked_that_day"):
            g.pop(k, None)
    return [g for g in openings
            if g["fillers"] or g["regulars_not_booked"] or g["new_to_group"]][:r["limit_groups"]]
SECTION_LIMIT_KEYS = {"weekly_regulars": "limit_weekly", "regulars_slipping": "limit_regulars",
                      "first_time_campers": "limit_first_camp", "recent_campers": "limit_camp",
                      "new_players": "limit_new", "been_a_while": "limit_while"}


def get_win_back_list() -> dict:
    """Finds players to reach out to, sorted into priority sections using the
    owner's settings from the Sheet. Each person appears in one section only.
    Nobody on the Do Not Contact list, and nobody contacted too recently, is
    ever included.

    Returns:
        A dict with these lists, in priority order:
        - "weekly_regulars": train most weeks, but nothing booked for the
          coming week. Has "usual_slot" (e.g. "Tuesday 5:00 PM").
        - "regulars_slipping": regulars who stopped booking.
        - "first_time_campers": their first time with him was a recent camp,
          nothing booked since. Offer rules.camp_offer as the next step.
        - "recent_campers": existing players who were at a recent camp,
          nothing booked since.
        - "new_players": came once or twice, never rebooked.
        - "been_a_while": gone a long time, but not too long.
        Each person has id, name, phone, last_visit, days_since_last_visit,
        last_session_type and total_past_visits (camp days not counted).
        Plus "group_openings": recurring group sessions in the coming days
        with open spots, each with session_type, day, time, coach,
        open_spots and "fillers" (people to invite, each with an id).
        Also "rules", "message_rules" and "today". Or {"error": ...}.
    """
    from collections import Counter
    from digest_agent import sheet as S
    try:
        appts = load_appointments()
        clients = load_clients(appts)
    except Exception as e:
        return friendly_error(e)
    r, dnc, history, msg_rules, note = load_rules()
    today = date.today()
    camp_words = [w.strip().lower() for w in str(r["camp_keyword"]).split(",") if w.strip()]

    def is_camp(kind: str) -> bool:
        return any(w in kind.lower() for w in camp_words)

    def contacts(name: str, phone: str) -> list:
        ph = S.norm_phone(phone)
        return [h for h in history if (ph and h["phone"] == ph) or S.names_match(h["player"], name)]

    def on_dnc(name: str) -> bool:
        return any(S.names_match(d["player"], name) for d in dnc)

    def cooled_down(mine: list, days: int) -> bool:
        cutoff = (today - timedelta(days=days)).isoformat()
        return not any(h["date"] >= cutoff for h in mine)

    sections = {k: [] for k in SECTION_ORDER}
    for c in clients.values():
        if not c["past"] or on_dnc(c["name"]):
            continue
        last_date, last_type = max(c["past"])
        days = (today - last_date).days
        sessions = [(d, k) for d, k in c["past"] if not is_camp(k)]       # camp days excluded
        camp_days = [d for d, k in c["past"] if is_camp(k)]
        visits = len(sessions)
        mine = contacts(c["name"], c["phone"])
        person = {
            "id": c["id"], "name": c["name"], "phone": c["phone"],
            "last_visit": last_date.isoformat(), "days_since_last_visit": days,
            "last_session_type": last_type, "total_past_visits": visits,
        }

        # 1. Weekly regulars with nothing booked in the coming days
        window_start = today - timedelta(weeks=r["weekly_window_weeks"])
        weeks_with_session = {(today - d).days // 7 for d, _ in sessions if d > window_start}
        if len(weeks_with_session) >= r["weekly_min_weeks"]:
            soon = today + timedelta(days=r["book_ahead_days"])
            if not any(d <= soon for d, _ in c["upcoming"]):
                if cooled_down(mine, r["weekly_cooldown_days"]):
                    recent = [(t, k) for t, k in c["past_times"]
                              if not is_camp(k) and t.date() > window_start]
                    slot = Counter((t.strftime("%A"), t.strftime("%I:%M %p").lstrip("0"))
                                   for t, _ in recent).most_common(1)
                    usual_type = Counter(k for _, k in recent).most_common(1)
                    person["usual_slot"] = f"{slot[0][0][0]} {slot[0][0][1]}" if slot else ""
                    person["usual_session_type"] = usual_type[0][0] if usual_type else last_type
                    if slot:
                        day_name = slot[0][0][0]
                        nxt = next(today + timedelta(days=i) for i in range(1, 8)
                                   if (today + timedelta(days=i)).strftime("%A") == day_name)
                        person["next_usual_session"] = f'{when_text(nxt)} at {slot[0][0][1]}'
                    locs = [l for l in c.get("locations", [])[-6:] if l]
                    person["usual_location"] = Counter(locs).most_common(1)[0][0] if locs else ""
                    person["weeks_trained_recently"] = len(weeks_with_session)
                    sections["weekly_regulars"].append(person)
            continue                       # weekly regulars never fall into the other sections

        # Everyone below has nothing booked at all, and respects the cooldown
        if c["upcoming"] or days > r["max_days_since_last"]:
            continue
        if not cooled_down(mine, r["cooldown_days"]):
            continue
        if len([h for h in mine if h["date"] > last_date.isoformat()]) >= r["max_reminders"]:
            continue

        # 2-3. Campers: camp in the last camp_days, nothing after it
        if camp_days and (today - max(camp_days)).days <= r["camp_days"] and last_date == max(camp_days):
            earlier = [d for d, _ in sessions if d < min(camp_days)]
            person["camp_type"] = next(k for d, k in sorted(c["past"], reverse=True) if is_camp(k))
            if not sessions:
                sections["first_time_campers"].append(person)
            elif earlier:
                sections["recent_campers"].append(person)
            continue

        # 4-6. The rest
        if days > r["regular_max_days"]:
            sections["been_a_while"].append(person)
        elif visits >= r["regular_min_visits"] and days >= r["regular_min_days"]:
            sections["regulars_slipping"].append(person)
        elif 1 <= visits < r["regular_min_visits"] and r["new_min_days"] <= days <= r["new_max_days"]:
            sections["new_players"].append(person)

    sort_keys = {
        "weekly_regulars": lambda p: (-p["weeks_trained_recently"], -p["total_past_visits"]),
        "regulars_slipping": lambda p: (-p["total_past_visits"], p["days_since_last_visit"]),
        "first_time_campers": lambda p: p["days_since_last_visit"],
        "recent_campers": lambda p: (-p["total_past_visits"], p["days_since_last_visit"]),
        "new_players": lambda p: p["days_since_last_visit"],
        "been_a_while": lambda p: (-p["total_past_visits"], p["days_since_last_visit"]),
    }
    ranked = {k: sorted(sections[k], key=sort_keys[k]) for k in SECTION_ORDER}
    limit = {k: r[SECTION_LIMIT_KEYS[k]] for k in SECTION_ORDER}
    out = {}

    # Priority 1: regulars (weekly regulars, then regulars slipping).
    for k in ("weekly_regulars", "regulars_slipping"):
        out[k] = ranked[k][:limit[k]]
    regulars_shown = {p["id"] for k in out for p in out[k]}

    # Priority 2: fillers for groups with open spots (never a regular above).
    def skip_filler(name: str, phone: str) -> bool:
        return on_dnc(name) or not cooled_down(contacts(name, phone), r["weekly_cooldown_days"])

    note_extra = ""
    try:
        out["group_openings"] = find_group_openings(appts, r, regulars_shown, skip_filler,
                                                    roster=load_roster())
    except Exception as e:
        out["group_openings"], note_extra = [], f" Group openings failed: {e}"
    fillers = {f["id"] for g in out["group_openings"] for f in g["fillers"] + g.get("new_to_group", [])}

    # Priority 3: everyone else, minus anyone already invited as a filler.
    for k in ("first_time_campers", "recent_campers", "new_players", "been_a_while"):
        out[k] = [p for p in ranked[k] if p["id"] not in fillers][:limit[k]]
    if note_extra:
        note = (note + note_extra).strip()
    parents = parent_lookup()
    for k in SECTION_ORDER:
        for p in out[k]:
            add_parent(p, parents)
    for g in out["group_openings"]:
        for p in g["fillers"] + g.get("new_to_group", []):
            add_parent(p, parents)
    out["rules"] = r
    out["message_rules"] = msg_rules
    out["today"] = today.strftime("%A")
    if note:
        out["note"] = note
    return out


def get_group_suggestions(day: str = "today", session: str = "") -> dict:
    """Answers questions like "is there anyone else I should add to this
    group session today?". For the recurring group sessions on one day, gives
    open spots, regulars who haven't booked, fillers (have done that group
    before) and players new to the group who fit it (from the master Sheet).
    Unlike the daily email, it ignores the cooldown, since the owner is asking.

    Args:
        day: "today", "tomorrow", a weekday name like "tuesday" (the next one),
            or a date "YYYY-MM-DD".
        session: Optional words to pick one group, e.g. "small group",
            "2015B", "5pm" or a coach name. Blank = every group that day.
    """
    from digest_agent import sheet as S
    today = date.today()
    d = day.strip().lower()
    try:
        if d in ("", "today"):
            target = today
        elif d == "tomorrow":
            target = today + timedelta(days=1)
        elif d in S.WEEKDAYS:
            target = next(today + timedelta(days=i) for i in range(0, 7)
                          if (today + timedelta(days=i)).strftime("%A").lower() == d)
        else:
            target = date.fromisoformat(d)
    except ValueError:
        return {"error": "Use today, tomorrow, a weekday, or a date like 2027-01-05."}
    try:
        appts = load_appointments()
    except Exception as e:
        return friendly_error(e)
    r, dnc, _history, _msg, _note = load_rules()

    def skip(name: str, phone: str) -> bool:      # Do Not Contact still applies
        return any(S.names_match(x["player"], name) for x in dnc)

    groups = find_group_openings(appts, r, set(), skip, roster=load_roster(), target_dates=[target])
    if session.strip():
        def norm(t: str) -> str:
            return re.sub(r"[^a-z0-9]", "", t.lower())
        words = [norm(w) for w in session.split() if norm(w)]

        def hay(g) -> str:          # "5:00 PM" also matches "5pm"
            return norm(f'{g["session_type"]} {g["time"]} {g["time"].replace(":00", "")} {g["coach"]}')
        groups = [g for g in groups if all(w in hay(g) for w in words)]
    if not groups:
        return {"date": target.isoformat(), "groups": [],
                "message": "No recurring group on that day has open spots (or none matched)."}
    return {"date": target.isoformat(), "groups": groups}


# ---------------------------------------------------------------------------
# NEW PLAYER INTEREST FORM
# ---------------------------------------------------------------------------
def match_bookings(responses: list, appts: list) -> dict:
    """response key -> sorted list of that family's appointments (dates) on or
    after the day they filled out the form. Matched by email, phone, or the
    player's name."""
    from collections import defaultdict
    from digest_agent import interest as I
    by_email, by_phone, by_name = defaultdict(list), defaultdict(list), defaultdict(list)
    for a in appts:
        when = appt_datetime(a)
        if not when:
            continue
        item = (when, (a.get("type") or "").strip())
        if a.get("email"):
            by_email[a["email"].strip().lower()].append(item)
        ph = I.phone_digits(a.get("phone"))
        if ph:
            by_phone[ph].append(item)
        nm = f'{a.get("firstName", "")} {a.get("lastName", "")}'
        from digest_agent import sheet as S
        if S.norm_name(nm):
            by_name[S.norm_name(nm)].append(item)
    from digest_agent import sheet as S
    out = {}
    for r in responses:
        found = set(by_email.get(r["email"].strip().lower(), []) if r["email"] else [])
        found |= set(by_phone.get(I.phone_digits(r["phone"]), []) if I.phone_digits(r["phone"]) else [])
        found |= set(by_name.get(S.norm_name(r["player"]), []))
        since = (r["submitted"].date() if r["submitted"] else date.min) - timedelta(days=1)
        out[r["key"]] = sorted(x for x in found if x[0].date() >= since)
    return out


def interest_person(r: dict, extra: Optional[dict] = None) -> dict:
    """What the agent needs to write a personal text to the parent."""
    today = date.today()
    p = {
        "id": r["key"], "player": r["player"], "parent": r["parent"], "phone": r["phone"],
        "email": r["email"], "birth_year": r["birth_year"], "club": r["club"], "team": r["team"],
        "positions": r["positions"], "biggest_limitation": r["limitation"],
        "training_interest": r["training_type"],
        "availability": {d: v for d, v in r["availability"].items() if v},
        "ideal_time": r["ideal_time"], "goals": r["goals"], "anything_else": r["anything_else"],
        "submitted": r["submitted"].date().isoformat() if r["submitted"] else "",
        "days_since_submitted": (today - r["submitted"].date()).days if r["submitted"] else None,
    }
    p.update(extra or {})
    return p


def build_interest_report(responses: list, bookings: dict, track: dict, r: dict, dnc: list) -> dict:
    from digest_agent import sheet as S
    today = date.today()
    new, follow, waiting, scheduled = [], [], [], []
    for x in responses:
        if any(S.names_match(d["player"], x["player"]) for d in dnc):
            continue
        booked = bookings.get(x["key"], [])
        t = track.get(x["key"], {})
        if x["scheduled"] or booked:
            scheduled.append(x)
            continue
        if not x["contacted"]:
            new.append(interest_person(x))
            continue
        if x["follow_up"]:
            continue                                   # followed up, still not booked: done
        contacted_on = t.get("contacted_on") or (x["submitted"].date().isoformat() if x["submitted"] else "")
        days = (today - date.fromisoformat(contacted_on)).days if contacted_on else 999
        if days >= r["follow_up_days"]:
            follow.append(interest_person(x, {"contacted_on": contacted_on, "days_since_contacted": days}))
        else:
            waiting.append(x)
    new.sort(key=lambda p: p["submitted"], reverse=True)
    follow.sort(key=lambda p: -p["days_since_contacted"])
    total = len(responses)
    return {
        "new_signups": new[:r["limit_interest_new"]],
        "follow_ups": follow[:r["limit_interest_followup"]],
        "summary": {
            "total_signups": total,
            "not_contacted_yet": len(new),
            "contacted_waiting": len(waiting),
            "follow_ups_due": len(follow),
            "scheduled": len(scheduled),
            "scheduled_percent": round(100 * len(scheduled) / total) if total else 0,
            "follow_up_days": r["follow_up_days"],
        },
    }


def get_interest_signups(status: str = "actionable") -> dict:
    """Families who filled out the New Player Interest Form, and where each
    one stands. Use for the interest form email and for questions like "who
    filled out the form but isn't scheduled yet?".

    Args:
        status: "actionable" (new sign-ups to contact + follow-ups due),
            "new", "follow_up", "scheduled", "waiting" (contacted, follow-up
            not due yet), or "all".

    Returns:
        new_signups / follow_ups: people with id, player, parent, phone, and
        everything they wrote on the form (goals, biggest_limitation,
        training_interest, availability, ideal_time, club, team...).
        summary: counts for the season. Or {"error": ...}.
    """
    from digest_agent import interest as I
    try:
        _ws, _cols, responses = I.load_responses()
        appts = load_appointments()
    except Exception as e:
        return friendly_error(e)
    r, dnc, _h, _m, _note = load_rules()
    track = {}
    if os.getenv("SHEET_ID"):
        try:
            from digest_agent import sheet as S
            track = I.tracking(S.open_sheet())
        except Exception:
            pass
    bookings = match_bookings(responses, appts)
    rep = build_interest_report(responses, bookings, track, r, dnc)
    s = status.strip().lower()
    if s in ("scheduled", "waiting", "all"):
        groups = {"scheduled": [], "waiting": [], "all": []}
        for x in responses:
            booked = bookings.get(x["key"], [])
            info = interest_person(x, {"contacted": x["contacted"], "scheduled": x["scheduled"] or bool(booked),
                                       "first_session": booked[0][0].date().isoformat() if booked else ""})
            groups["all"].append(info)
            if x["scheduled"] or booked:
                groups["scheduled"].append(info)
            elif x["contacted"] and not x["follow_up"]:
                groups["waiting"].append(info)
        return {"people": groups[s], "summary": rep["summary"]}
    if s == "new":
        return {"new_signups": rep["new_signups"], "summary": rep["summary"]}
    if s == "follow_up":
        return {"follow_ups": rep["follow_ups"], "summary": rep["summary"]}
    return rep


def mark_interest(player: str, box: str) -> dict:
    """Ticks a box on the New Player Interest Form for one family, when the
    owner says so (e.g. "I texted the Lopez family" -> contacted).

    Args:
        player: The player's name as on the form.
        box: One of "contacted", "follow_up", "scheduled", "client_list",
            "second_session".
    """
    from digest_agent import interest as I
    try:
        ws, cols, responses = I.load_responses()
    except Exception as e:
        return {"error": str(e)}
    hits = I.find(responses, name=player)
    if not hits:
        return {"error": f"No one named '{player}' on the interest form."}
    if len(hits) > 1:
        return {"matches": [h["player"] for h in hits]}
    return I.set_flag(ws, cols, hits[0], box.strip().lower().replace(" ", "_").rstrip("?"),
                      by="agent (owner request)")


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
            ("weekly_regulars", "regulars_slipping", "first_time_campers",
            "recent_campers", "new_players", "been_a_while").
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
            cooldown_days, max_reminders, sign_off, email_title, weekly_min_weeks,
            weekly_window_weeks, book_ahead_days, weekly_cooldown_days,
            limit_weekly, camp_keyword, camp_days, camp_offer,
            limit_first_camp, limit_camp, group_keyword, group_min_weeks,
            group_window_weeks, filler_lookback_days,
            limit_fillers_per_group, limit_groups, limit_new_to_group,
            play_up_years, rating_tolerance, follow_up_days,
            limit_interest_new, limit_interest_followup.
        value: The new value (a number, except sign_off, email_title,
            camp_keyword, camp_offer and group_keyword, which are text).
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
def search_players(gender: str = "", birth_years: str = "", team_or_club: str = "",
                   classification: str = "", available_day: str = "",
                   include_wait_list: bool = True, limit: int = 40) -> dict:
    """Lists players from the master Sheet that match ALL the filters given.
    Use for questions like "all 2015 boys", "girls born 2012-2013 on Surf",
    "B+ or better 2014 boys free on Tuesdays", "who plays for San Juan SC".

    Args:
        gender: "boys"/"male"/"M" or "girls"/"female"/"F". Blank = any.
        birth_years: one year "2015", a range "2014-2016", or a list
            "2013, 2015". Blank = any.
        team_or_club: words to look for in Current Club or Current Team,
            e.g. "surf", "san juan", "u12 ecnl". Blank = any.
        classification: the player's level (Classification column): "B+"
            (exactly), "B+ or better", "B or lower", or a range "B to A-".
            Blank = any.
        available_day: a weekday ("tuesday") to keep only players not marked
            "No" for it; those who said they're free come first. Blank = any.
        include_wait_list: also search the Wait List tab.
        limit: max players to return.

    Returns:
        {"count": total matches, "players": [name, gender, birth_year,
        classification, club, team, positions, coach, availability, phone,
        waitlisted]} sorted by birth year, then rating (best first).
    """
    roster = load_roster()
    if not roster:
        return {"error": "Couldn't read the master Sheet (is SHEET_ID set and shared with the robot?)."}

    want_gender = gender_value(gender) if gender.strip() else ""
    if gender.strip().lower() in ("boy", "boys"):
        want_gender = "M"
    if gender.strip().lower() in ("girl", "girls"):
        want_gender = "F"

    # "2015", "2014-2016", "2014 to 2016", "2013, 2015"
    nums = [int(y) for y in re.findall(r"(?:19|20)\d\d", birth_years or "")]
    if len(nums) == 2 and re.search(r"\d\s*(?:-|\u2013|to)\s*(?:19|20)\d\d", birth_years):
        years = set(range(min(nums), max(nums) + 1))
    else:
        years = set(nums)

    words = [w for w in re.findall(r"[a-z0-9]+", team_or_club.lower())
             if w not in ("fc", "sc", "soccer", "club", "team", "the")]
    # Level: "B+", "B+ or better", "B or lower", "B to A-"
    cls = classification.strip().upper()
    levels = [rating_value(x) for x in re.findall(r"[ABC][+-]?(?![A-Z])", cls)]
    levels = [x for x in levels if x is not None]
    lo_level = hi_level = None
    if levels:
        if len(levels) >= 2:
            lo_level, hi_level = min(levels[:2]), max(levels[:2])
        elif re.search(r"(OR BETTER|AND UP|AND ABOVE|OR HIGHER|ABOVE|AT LEAST|\+$)", cls.replace(cls.split()[0], "", 1)):
            lo_level = levels[0]
        elif re.search(r"(OR LOWER|OR BELOW|AND BELOW|AND UNDER|OR WORSE|BELOW|UNDER|AT MOST)", cls):
            hi_level = levels[0]
        else:
            lo_level = hi_level = levels[0]
    day = available_day.strip().title()

    found = []
    for p in roster:
        if p["waitlisted"] and not include_wait_list:
            continue
        if want_gender and p["gender"] != want_gender:
            continue
        if years and p["birth_year"] not in years:
            continue
        if words:
            hay = f'{p["club_raw"]} {p["team_raw"]}'.lower()
            if not all(w in hay for w in words):
                continue
        if lo_level is not None or hi_level is not None:
            if p["rating"] is None:
                continue
            if (lo_level is not None and p["rating"] < lo_level) or (hi_level is not None and p["rating"] > hi_level):
                continue
        avail = ""
        if day:
            avail = p["availability"].get(day, "")
            if avail.lower() in NEGATIVE:
                continue
        found.append({
            "name": p["name"], "gender": {"M": "boy", "F": "girl"}.get(p["gender"], ""),
            "birth_year": p["birth_year"], "classification": p["rating_text"],
            "club": p["club_raw"], "team": p["team_raw"], "positions": p["positions"],
            "coach": p["coach"], "phone": p["phone_raw"], "waitlisted": p["waitlisted"],
            "availability": {d: v for d, v in p["availability"].items() if v},
            "_free": bool(avail),
        })
    found.sort(key=lambda x: (not x["_free"], x["birth_year"] or 0,
                              -(rating_value(x["classification"]) if rating_value(x["classification"]) is not None else -1),
                              x["name"]))
    for x in found:
        x.pop("_free")
    return {"count": len(found), "players": found[:max(1, limit)]}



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
        "You are the assistant to Coach Nick, who runs Next Phase Soccer Training, "
        "a youth soccer training business. You draft text messages he sends "
        "personally from his own phone, usually to the player's PARENT. He "
        "dislikes anything that feels automated, so every text must sound like he "
        "typed it himself.\n\n"
        "HIS VOICE (match it closely):\n"
        "- Opens with 'Hi <parent first name>!' or 'Hey <name>,'. On Sundays and "
        "Mondays he often adds 'hope you all had a great weekend!'.\n"
        "- Core phrases: 'Just wanted to check in and see if <player> is "
        "available...', 'Please let me know if <player> is available and "
        "interested in training.', 'We'd be happy to have him/her.', 'Please let "
        "me know, thanks!'.\n"
        "- Friendly, polite, a little enthusiastic; short paragraphs; at most one "
        "emoji, usually none (he sometimes uses 🙌).\n"
        "- Longer messages (first contact, after a first session) can sign off "
        "'Thanks,\\n– Coach Nick Potts'. Quick check-ins end with 'Thanks!'.\n"
        "- He prefers 1:2 and small group training over 1:1 (better value for "
        "families, players compete and learn together); suggest those when they fit.\n"
        "- Examples of his texts (names replaced):\n"
        "  'Hi <parent>, hope you all have had a great weekend! I just wanted to let "
        "you know that I'll be having the advanced 2015 boys group session tomorrow "
        "at 12:15pm. Please let me know if <player> is available then and interested "
        "in training. We'd be happy to have him. Thanks!'\n"
        "  'Hey <parent>, hope you had a great weekend! Just wanted to check in and "
        "see if <player> is available tomorrow to do a 1:2 session with myself and "
        "<other player> at 11am. Please let me know, thanks!'\n"
        "  'Hi <parent>! Just wanted to check in and see how <player> is doing with "
        "soccer lately. You mentioned how she wanted to be more consistent & "
        "confident, play more game time, learn to beat a player 1:1, and improve her "
        "footwork. I'd be more than happy to help her with all of that. Please let "
        "me know if you're still interested in training and development for your "
        "daughter, and we could discuss options and find a day/time to get her "
        "started. Thanks!'\n"
        "RULES: no prices, no guilt-tripping, never invent details (times, places, "
        "teammates) that are not in the data. Keep quick texts under 300 "
        "characters; first-contact messages to new families can be longer "
        "(up to about 600).\n\n"
        "INTEREST FORM: get_interest_signups returns families who filled out the "
        "New Player Interest Form. Text the PARENT by first name.\n"
        "- new_signups (never contacted): thank them for filling out the form, "
        "reflect back 1-2 specific things they wrote (goals, biggest_limitation, "
        "training_interest), say you'd be happy to help, and suggest a next step "
        "that fits their availability or ideal_time (small group or 1:2 if their "
        "interest allows). Ask them to let you know. Sign 'Thanks,\\n– Coach Nick Potts'.\n"
        "- follow_ups (contacted, never booked): like his check-in example above: "
        "how is <player> doing with soccer lately, mention what they wanted to work "
        "on, still interested, happy to find a day/time.\n\n"
        "WHO TO TEXT TODAY (get_win_back_list): every person has 'parent' (may be "
        "blank) and the player's 'name'. Texts go to the parent's phone: open with "
        "'Hi <parent first name>!' when parent is known, otherwise just 'Hi!' and "
        "refer to the player by first name. Never greet the parent with the "
        "player's name. get_win_back_list.today is today's weekday; on Sunday or "
        "Monday add 'hope you all had a great weekend!'. Use 'he/him' or 'she/her' only if you know; otherwise "
        "use the player's name. Say WHEN (use the given when / next_usual_session "
        "text like 'tomorrow at 5:30 PM') and WHERE only if a location is given. "
        "Write each section like the matching example of his:\n"
        "- weekly_regulars (train most weeks, nothing booked for their usual "
        "session): his weekly check-in. 'Hi <parent>! Just wanted to check in and "
        "see if <player> is available <next_usual_session> [at <usual_location>] and "
        "interested in training. Please let me know, thanks!' Mention the session "
        "type casually (small group, 1:2) if it helps. Never imply they missed "
        "anything.\n"
        "- regulars_slipping (trained a lot, not in a while): like his group "
        "example. 'Hi <parent>, hope you all are doing well! I just wanted to let "
        "you know we still have <session type> going [on <day>]. Please let me know "
        "if <player> is available and interested in training again. We'd be happy "
        "to have him/her. Thanks!'\n"
        "- group_openings fillers (did this group before, not regulars): like his "
        "1:2 example. 'Hey <parent>, just wanted to check in and see if <player> is "
        "available <when> to join the <session type> at <time> [at <location>]. "
        "Please let me know, thanks!' Mention the coach by name if it isn't Nick.\n"
        "- group_openings new_to_group (never been in this group, fits it): 'Hi "
        "<parent>! I'll be having a <session type> <when> at <time> [at <location>] "
        "with players around <player>'s age and level. Please let me know if "
        "<player> is available and interested in joining. We'd be happy to have "
        "him/her. Thanks!' If waitlisted, say a spot opened up. If plays_up, say "
        "it's a slightly older group that fits their level.\n"
        "- first_time_campers: like his after-first-session follow-up, shorter. "
        "Thank them for coming to <camp>, it was great getting to work with "
        "<player>, then suggest <rules.camp_offer> to keep developing, and ask them "
        "to let you know if they're interested. Sign 'Thanks,\\n– Coach Nick Potts'.\n"
        "- recent_campers: great having <player> at <camp>; to keep it going, "
        "suggest getting back into training (small group or 1:2 with a teammate "
        "or friend). Please let me know if interested. Thanks!\n"
        "- new_players (came once or twice): like his after-first-session "
        "follow-up, shorter: it was great getting to work with <player>; ask if "
        "they'd like to set up the next session; offer small group or 1:2 as an "
        "option. Please let me know, thanks!\n"
        "- been_a_while: like his form follow-up: 'Hi <parent>! Just wanted to "
        "check in and see how <player> is doing with soccer lately. I'd be more than "
        "happy to help keep developing his/her game. Please let me know if you're "
        "still interested in training and we can find a day/time. Thanks!'\n"
        "Where it fits, gently suggest 1:2 or small group (e.g. 'if anyone else "
        "would like to join, we could make it a 1:2'), never pushy. Session and "
        "camp names in the data are long (e.g. 'Thanksgiving Training Camp "
        "(2018-2015s)', '1:2 Training with Coach Juan', 'Small-Group Training'). "
        "Say them the way he would: 'Thanksgiving camp', '1:2 with Coach Juan', "
        "'small group session'. Never paste birth-year ranges.\n\n"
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
        "(weekly_regulars, regulars_slipping, first_time_campers, recent_campers, "
        "new_players, been_a_while) applies only to texts in that section. The owner's rules win over the general style above.\n\n"
        "SIGN-OFF: get_win_back_list returns rules.sign_off; if it is not blank, "
        "end every text with it.\n\n"
        "OWNER REPLIES: when given a reply the owner wrote to the daily email, do "
        "what it asks with your tools: skip or pause someone -> "
        "add_to_do_not_contact (turn 'until March' into a YYYY-MM-DD date in the "
        "future); bring someone back -> remove_from_do_not_contact; change how the "
        "email works -> update_setting (check show_settings if unsure); change the "
        "wording, tone, greetings or what texts mention -> add_message_rule (or "
        "remove_message_rule to stop one; show_message_rules to list them); "
        "'I contacted / followed up with / scheduled <player>' about an interest "
        "form family -> mark_interest; change a "
        "player's details or notes -> update_player; questions -> answer them with "
        "find_player, show_settings or show_do_not_contact. Never change anything "
        "the owner did not ask for. If something needs a feature you do not have, "
        "say it was passed on to Nina as a feature request.\n\n"
        "QUICK CHAT: the owner may chat with you directly. Keep answers short "
        "and phone-friendly. For questions about who to add to a group session "
        "(today, tomorrow, a weekday), call get_group_suggestions; list regulars "
        "not booked first, then fillers, then new-to-group players, each with a "
        "one-line reason and their phone number, and offer to draft texts. For "
        "'who should I text today', call get_win_back_list and summarize.\n\n"
        "AVAILABILITY: when the owner says when a player is free (e.g. 'Jake can do "
        "Mondays and Wednesdays after 5'), call update_player once per day with "
        "column 'Available: MONDAY' ... 'Available: FRIDAY' and the value in his words "
        "(e.g. 'After 5pm' or 'Yes'). If he says a player CAN'T do a day, set that "
        "day to 'No'. There are no weekend columns. This availability is used to pick "
        "and order group fillers and new-to-group suggestions (players marked 'No' "
        "for a day are skipped). Confirm what you changed.\n\n"
        "PLAYER LISTS: to list or count players by gender, birth year, team or "
        "club, level/rating (Classification) or weekday availability (e.g. 'all 2015 boys on Surf', 'B+ "
        "or better girls born 2012-2013'), call search_players with the filters "
        "that apply. Show name, birth year, rating and team, keep it short, and "
        "say the total count.\n\n"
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
           find_player, update_player, search_players, add_to_do_not_contact,
           remove_from_do_not_contact, show_do_not_contact, show_settings,
           update_setting, add_message_rule, remove_message_rule,
           show_message_rules, get_group_suggestions, get_interest_signups,
           mark_interest],
)
