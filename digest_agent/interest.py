"""The New Player Interest Form (Google Sheet of form responses).

The agent NEVER changes what families typed. It only ticks these boxes:
    Contacted?   Scheduled?   > Client List?   Follow Up   2nd session?
Dates of when someone was contacted / followed up are kept in the
"Interest Tracking" tab of the master Sheet, not in the form Sheet.
"""
import hashlib
import hmac
import os
import re
from datetime import date, datetime
from typing import Optional

import gspread

from digest_agent import sheet as S

INTEREST_SHEET_ID = os.getenv("INTEREST_SHEET_ID", "")
TRACK_TAB = "Interest Tracking"
TRACK_HEADERS = ["Key", "Player", "Contacted on", "Followed up on", "Scheduled on", "First session"]

# Our name -> how the form's header starts (spaces/case ignored).
FIELDS = {
    "timestamp": "timestamp",
    "player": "player name",
    "parent": "parent/guardian name",
    "email": "email",
    "phone": "phone number",
    "birth_year": "player birth year",
    "club": "current club",
    "team": "current team",
    "positions": "primary position",
    "limitation": "which area best describes",
    "training_type": "training type",
    "avail_monday": "available training times (select all that apply) [monday]",
    "avail_tuesday": "available training times (select all that apply) [tuesday]",
    "avail_wednesday": "available training times (select all that apply) [wednesday]",
    "avail_thursday": "available training times (select all that apply) [thursday]",
    "avail_friday": "available training times (select all that apply) [friday]",
    "ideal_time": "ideal weekly training time",
    "goals": "what does your player hope",
    "heard_from": "how did you hear",
    "anything_else": "anything else",
    "contacted": "contacted?",
    "scheduled": "scheduled?",
    "client_list": "> client list?",
    "follow_up": "follow up",
    "second_session": "2nd session?",
    "notes": "notes",
}
# The only columns the agent may ever write to.
FLAG_FIELDS = ["contacted", "scheduled", "client_list", "follow_up", "second_session"]
FLAG_LABELS = {"contacted": "Contacted?", "scheduled": "Scheduled?", "client_list": "> Client List?",
               "follow_up": "Follow Up", "second_session": "2nd session?"}
TRUTHY = {"true", "yes", "y", "x", "✓", "✔", "done", "1", "checked"}


def is_checked(value: str) -> bool:
    return str(value or "").strip().lower() in TRUTHY


def parse_timestamp(text: str) -> Optional[datetime]:
    text = str(text or "").strip()
    for fmt in ("%m/%d/%Y %H:%M:%S", "%m/%d/%Y %H:%M", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def row_key(timestamp: str, player: str) -> str:
    """Stable id for a response, even if rows get sorted."""
    return f"{str(timestamp).strip()}|{S.norm_name(player)}"


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------
def open_form():
    if not INTEREST_SHEET_ID:
        raise RuntimeError("INTEREST_SHEET_ID is missing from .env / secrets")
    try:
        return S.client().open_by_key(INTEREST_SHEET_ID).get_worksheet(0)
    except PermissionError:
        raise RuntimeError(f"No access to the interest form Sheet. Share it with {S.robot_email()} as Editor.") from None


def column_map(headers: list) -> dict:
    """Our field name -> column index, matching each header by how it starts."""
    norm = [S.norm_header(h) for h in headers]
    out = {}
    for field, start in FIELDS.items():
        for i, h in enumerate(norm):
            if h.startswith(start) and i not in out.values():
                if field == "email" and "parent" in h:
                    continue
                out[field] = i
                break
    return out


def load_responses(ws=None) -> tuple:
    """Returns (worksheet, column map, [response dicts])."""
    ws = ws or open_form()
    values = ws.get_all_values()
    if not values:
        return ws, {}, []
    cols = column_map(values[0])
    out = []
    for n, row in enumerate(values[1:], start=2):
        get = lambda f: str(row[cols[f]]).strip() if f in cols and cols[f] < len(row) else ""  # noqa: E731
        if not get("player") and not get("parent"):
            continue
        r = {f: get(f) for f in FIELDS}
        r["row"] = n
        r["key"] = row_key(r["timestamp"], r["player"])
        r["submitted"] = parse_timestamp(r["timestamp"])
        for f in FLAG_FIELDS:
            r[f] = is_checked(r[f])
        r["availability"] = {d.title(): r.pop(f"avail_{d}") for d in
                             ("monday", "tuesday", "wednesday", "thursday", "friday")}
        out.append(r)
    return ws, cols, out


# ---------------------------------------------------------------------------
# Writing (boxes only) and tracking dates
# ---------------------------------------------------------------------------
def set_flag(ws, cols: dict, response: dict, field: str, by: str, master_sh=None) -> dict:
    if field not in FLAG_FIELDS:
        return {"error": f"Only these boxes can be ticked: {', '.join(FLAG_LABELS.values())}"}
    if field not in cols:
        return {"error": f"The form Sheet has no '{FLAG_LABELS[field]}' column."}
    ws.update(range_name=gspread.utils.rowcol_to_a1(response["row"], cols[field] + 1),
              values=[[True]], value_input_option="USER_ENTERED")
    sh = master_sh or (S.open_sheet() if S.SHEET_ID else None)
    if sh:
        track(sh, response, field)
        S.write_log(sh, [("Interest form box", response["player"], FLAG_LABELS[field], "", "checked", by)])
    return {"player": response["player"], "checked": FLAG_LABELS[field]}


def track_ws(sh):
    return S.ensure_tab(sh, TRACK_TAB, TRACK_HEADERS)


def tracking(sh) -> dict:
    out = {}
    for row in track_ws(sh).get_all_values()[1:]:
        row = row + [""] * len(TRACK_HEADERS)
        if row[0]:
            out[row[0]] = {"contacted_on": row[2], "followed_up_on": row[3],
                           "scheduled_on": row[4], "first_session": row[5]}
    return out


def track(sh, response: dict, field: str, first_session: str = "") -> None:
    """Records today's date for contacted / follow_up / scheduled."""
    column = {"contacted": 3, "follow_up": 4, "scheduled": 5}.get(field)
    if not column:
        return
    ws = track_ws(sh)
    rows = ws.get_all_values()
    today = date.today().isoformat()
    for i, row in enumerate(rows[1:], start=2):
        if row and row[0] == response["key"]:
            if len(row) < column or not row[column - 1]:
                ws.update(range_name=gspread.utils.rowcol_to_a1(i, column), values=[[today]],
                          value_input_option="RAW")
            if first_session:
                ws.update(range_name=gspread.utils.rowcol_to_a1(i, 6), values=[[first_session]],
                          value_input_option="RAW")
            return
    new = [response["key"], response["player"], "", "", "", first_session]
    new[column - 1] = today
    ws.append_row(new, value_input_option="RAW")


# ---------------------------------------------------------------------------
# Signed "Mark contacted" links (so a link can't be forged)
# ---------------------------------------------------------------------------
def sign(key: str, field: str) -> str:
    secret = os.getenv("MARK_SECRET", "")
    if not secret:
        return ""
    return hmac.new(secret.encode(), f"{key}|{field}".encode(), hashlib.sha256).hexdigest()[:32]


def check_signature(key: str, field: str, signature: str) -> bool:
    expected = sign(key, field)
    return bool(expected) and hmac.compare_digest(expected, signature or "")


def find(responses: list, key: str = "", name: str = "") -> list:
    if key:
        return [r for r in responses if r["key"] == key]
    return [r for r in responses if S.names_match(r["player"], name)
            or S.norm_name(r["player"]) == S.norm_name(name)
            or (len(S.norm_name(name).split()) == 1 and S.norm_name(name) in S.norm_name(r["player"]).split())]


def phone_digits(text: str) -> str:
    d = re.sub(r"\D", "", str(text or ""))
    return d[-10:] if len(d) >= 10 else ""
