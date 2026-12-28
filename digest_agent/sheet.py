"""Reading and writing the master Google Sheet.

The master is the "Form Responses 1" tab (filled by the new player interest
form and by hand). The agent only ever:
  - fills cells that are BLANK, and
  - adds new rows for Acuity clients who are not in the Sheet yet.
It never deletes anything or overwrites what a person or the form entered.
Every write is recorded in the "Change Log" tab.
"""
import json
import os
import re
from datetime import datetime
from typing import Optional

import gspread

SHEET_ID = os.getenv("SHEET_ID", "")
MASTER_TAB = "Form Responses 1"
WAITLIST_TAB = "Wait List"
LOG_TAB = "Change Log"
LOG_HEADERS = ["When", "Action", "Player", "Column", "Old value", "New value", "By"]

# Columns the agent adds at the far right of the master tab (if missing).
EXTRA_COLUMNS = ["Email", "Phone", "Acuity Name", "Added By"]

# Columns the agent may change when the owner asks (by email reply or chat).
EDITABLE_COLUMNS = [
    "Classification", "Coach", "Coach Notes", "Ideal Weekly Training Time",
    "Available: MONDAY", "Available: TUESDAY", "Available: WEDNESDAY",
    "Available: THURSDAY", "Available: FRIDAY", "Training Type (Interest)",
    "Current Club", "Current Team", "Position(s)", "Birth Year", "Email", "Phone",
]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def norm_header(h: str) -> str:
    """'Birth Year ' and 'birth year' are the same column."""
    return re.sub(r"\s+", " ", str(h or "")).strip().lower()


def norm_name(name: str) -> str:
    """'  Jake  O'Neil-Smith ' -> 'jake oneil smith' for matching."""
    name = re.sub(r"[^a-z0-9 ]", " ", str(name or "").lower().replace("'", ""))
    return re.sub(r"\s+", " ", name).strip()


def norm_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", str(phone or ""))
    return digits[-10:] if len(digits) >= 10 else ""


def norm_email(email: str) -> str:
    return str(email or "").strip().lower()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


# ---------------------------------------------------------------------------
# Connecting
# ---------------------------------------------------------------------------
def client() -> gspread.Client:
    """Uses GOOGLE_SERVICE_ACCOUNT_JSON (GitHub) or service_account.json (local)."""
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    if raw:
        return gspread.service_account_from_dict(json.loads(raw))
    path = os.path.join(os.path.dirname(__file__), "service_account.json")
    return gspread.service_account(filename=path)


def robot_email() -> str:
    raw = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON", "").strip()
    try:
        if raw:
            return json.loads(raw).get("client_email", "")
        with open(os.path.join(os.path.dirname(__file__), "service_account.json")) as f:
            return json.load(f).get("client_email", "")
    except Exception:
        return "(the service account)"


def open_sheet():
    if not SHEET_ID:
        raise RuntimeError("SHEET_ID is missing from .env / GitHub secrets")
    try:
        return client().open_by_key(SHEET_ID)
    except PermissionError:
        raise RuntimeError(f"No access to the Sheet. Share it with {robot_email()} as Editor.") from None
    except gspread.SpreadsheetNotFound:
        raise RuntimeError("Sheet not found: check SHEET_ID, and that it's shared with "
                           f"{robot_email()} as Editor.") from None
    except FileNotFoundError:
        raise RuntimeError("digest_agent/service_account.json is missing.") from None


class Tab:
    """One worksheet, with columns looked up by name (spaces/case ignored)."""

    def __init__(self, ws):
        self.ws = ws
        values = ws.get_all_values()
        self.headers = values[0] if values else []
        self.rows = values[1:] if values else []
        self.col = {norm_header(h): i for i, h in enumerate(self.headers) if h.strip()}

    def get(self, row: list, column: str) -> str:
        i = self.col.get(norm_header(column))
        return row[i].strip() if i is not None and i < len(row) else ""

    def has(self, column: str) -> bool:
        return norm_header(column) in self.col

    def header_text(self, column: str) -> str:
        return self.headers[self.col[norm_header(column)]]


def log_tab(sh):
    try:
        return sh.worksheet(LOG_TAB)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(LOG_TAB, rows=1000, cols=len(LOG_HEADERS))
        ws.append_row(LOG_HEADERS)
        return ws


def write_log(sh, entries: list) -> None:
    """entries: [(action, player, column, old, new, by)]"""
    if entries:
        log_tab(sh).append_rows([[now_str(), *e] for e in entries],
                                value_input_option="RAW")


def ensure_extra_columns(ws, tab: Tab) -> list:
    """Adds the agent's columns at the far right of the header row."""
    missing = [c for c in EXTRA_COLUMNS if not tab.has(c)]
    if not missing:
        return []
    start = len(tab.headers) + 1
    needed = start + len(missing) - 1
    if ws.col_count < needed:
        ws.add_cols(needed - ws.col_count)
    ws.update(range_name=gspread.utils.rowcol_to_a1(1, start),
              values=[missing], value_input_option="RAW")
    return missing


# ---------------------------------------------------------------------------
# Looking up and updating one player (used by the agent's tools)
# ---------------------------------------------------------------------------
def find_rows(tab: Tab, name: str) -> list:
    """Row numbers (1-based, sheet numbering) whose Player Name matches.
    Exact match first; otherwise every row containing all the words."""
    target = norm_name(name)
    exact, partial = [], []
    for i, row in enumerate(tab.rows, start=2):
        player = norm_name(tab.get(row, "Player Name"))
        if not player:
            continue
        if player == target:
            exact.append(i)
        elif all(w in player.split() for w in target.split()):
            partial.append(i)
    return exact or partial


def row_as_dict(tab: Tab, sheet_row: int) -> dict:
    row = tab.rows[sheet_row - 2]
    return {h.strip(): (row[i].strip() if i < len(row) else "")
            for i, h in enumerate(tab.headers) if h.strip()}


def update_cell(sh, tab: Tab, sheet_row: int, column: str, value: str, by: str) -> dict:
    i = tab.col[norm_header(column)]
    row = tab.rows[sheet_row - 2]
    old = row[i].strip() if i < len(row) else ""
    tab.ws.update(range_name=gspread.utils.rowcol_to_a1(sheet_row, i + 1),
                  values=[[value]], value_input_option="RAW")
    write_log(sh, [("Updated", tab.get(row, "Player Name"), tab.header_text(column), old, value, by)])
    return {"player": tab.get(row, "Player Name"), "column": tab.header_text(column),
            "old_value": old, "new_value": value}


def master(sh=None):
    sh = sh or open_sheet()
    return sh, Tab(sh.worksheet(MASTER_TAB))


def waitlist(sh) -> Optional[Tab]:
    try:
        return Tab(sh.worksheet(WAITLIST_TAB))
    except gspread.WorksheetNotFound:
        return None


# ---------------------------------------------------------------------------
# Agent tabs: Settings, Do Not Contact, Contact Log
# ---------------------------------------------------------------------------
SETTINGS_TAB = "Settings"
DNC_TAB = "Do Not Contact"
CONTACT_TAB = "Contact Log"

# key: (default, what it means). He can edit these in the Sheet or by reply.
SETTINGS = {
    "regular_min_visits": (3, "Visits needed to count as a regular"),
    "regular_min_days": (14, "Days without a session before a regular counts as slipping"),
    "regular_max_days": (45, "After this many days, regulars move to 'Been a while'"),
    "new_min_days": (7, "Days after a new player's session before following up"),
    "new_max_days": (45, "Stop following up with new players after this many days"),
    "max_days_since_last": (100, "Never contact anyone gone longer than this many days"),
    "limit_regulars": (5, "Max people in 'Regulars slipping'"),
    "limit_new": (4, "Max people in 'New players'"),
    "limit_while": (3, "Max people in 'Been a while'"),
    "cooldown_days": (21, "Days before the same person can appear in the email again"),
    "max_reminders": (2, "Stop suggesting someone after this many reminders with no booking"),
    "sign_off": ("", "Optional sign-off for texts, e.g. '- Coach Nick' (blank = none)"),
    "email_title": ("Who to text today", "Title and subject line of the daily email"),
    # Weekly regulars: keep them booked every week
    "weekly_min_weeks": (3, "Weeks with a session (out of weekly_window_weeks) to count as a weekly regular"),
    "weekly_window_weeks": (4, "How many recent weeks to look at for weekly regulars"),
    "book_ahead_days": (7, "Flag weekly regulars with nothing booked in this many days"),
    "weekly_cooldown_days": (6, "Days before the same weekly regular can be flagged again"),
    "limit_weekly": (8, "Max people in 'Weekly regulars not booked'"),
    # Group sessions with open spots (fillers)
    "group_keyword": ("group", "Appointment types containing this word are group sessions (comma-separate several)"),
    "group_min_weeks": (3, "A group time counts as recurring if it ran this many of the last group_window_weeks"),
    "group_window_weeks": (6, "How many recent weeks to look at for recurring groups"),
    "filler_lookback_days": (90, "Suggest fillers who did this kind of group in the last this-many days"),
    "limit_fillers_per_group": (4, "Max filler suggestions per group"),
    "limit_groups": (4, "Max groups with open spots shown"),
    # New players for groups (from the master Sheet), lowest priority
    "limit_new_to_group": (3, "Max new-to-this-group suggestions per group (only for spots still open)"),
    "play_up_years": (1, "How many years younger a highly rated player can be to play up"),
    "rating_tolerance": (1, "How many steps below the group's usual rating a same-age player can be (A-, B+ ... = steps)"),
    # New Player Interest Form email
    "follow_up_days": (14, "Days after contacting a form sign-up (with no booking) before suggesting a follow-up"),
    "limit_interest_new": (10, "Max new form sign-ups shown per email"),
    "limit_interest_followup": (6, "Max follow-ups shown per email"),
    # Camps
    "camp_keyword": ("camp", "Appointment types containing this word count as camps (comma-separate several)"),
    "camp_days": (30, "Follow up with campers from camps in the last this-many days"),
    "camp_offer": ("small group training", "What to offer first-time campers as their next step"),
    "limit_first_camp": (5, "Max people in 'First-time campers'"),
    "limit_camp": (5, "Max people in 'Recent camp players'"),
}


def ensure_tab(sh, name: str, headers: list, seed: Optional[list] = None):
    try:
        return sh.worksheet(name)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(name, rows=500, cols=max(len(headers), 4))
        ws.append_rows([headers] + (seed or []), value_input_option="RAW")
        return ws


def settings_ws(sh):
    seed = [[k, str(v[0]), v[1]] for k, v in SETTINGS.items()]
    return ensure_tab(sh, SETTINGS_TAB, ["Setting", "Value", "What it means"], seed)


def get_settings(sh) -> dict:
    """Defaults, overridden by whatever is in the Settings tab.
    New settings added in code are appended to the tab automatically."""
    out = {k: v[0] for k, v in SETTINGS.items()}
    ws = settings_ws(sh)
    rows = ws.get_all_values()
    present = {r[0].strip() for r in rows[1:] if r}
    missing = [[k, str(v[0]), v[1]] for k, v in SETTINGS.items() if k not in present]
    if missing:
        ws.append_rows(missing, value_input_option="RAW")
    for row in rows[1:]:
        if len(row) < 2 or row[0].strip() not in SETTINGS:
            continue
        key, raw = row[0].strip(), row[1].strip()
        default = SETTINGS[key][0]
        if isinstance(default, int):
            try:
                out[key] = int(float(raw))
            except ValueError:
                pass            # bad value in the Sheet: keep the default
        else:
            out[key] = raw
    return out


def set_setting(sh, key: str, value: str, by: str) -> dict:
    if key not in SETTINGS:
        return {"error": f"Unknown setting '{key}'. Settings: {', '.join(SETTINGS)}"}
    if isinstance(SETTINGS[key][0], int):
        try:
            value = str(int(float(value)))
        except ValueError:
            return {"error": f"'{key}' needs a number."}
    ws = settings_ws(sh)
    rows = ws.get_all_values()
    for i, row in enumerate(rows[1:], start=2):
        if row and row[0].strip() == key:
            old = row[1] if len(row) > 1 else ""
            ws.update(range_name=f"B{i}", values=[[value]], value_input_option="RAW")
            break
    else:
        old = ""
        ws.append_row([key, value, SETTINGS[key][1]])
    write_log(sh, [("Setting changed", "", key, old, value, by)])
    return {"setting": key, "old_value": old, "new_value": value}


def names_match(a: str, b: str) -> bool:
    """'Jane Doe' matches 'jane doe'; 'Jane' alone does not match 'Jane Doe'."""
    na, nb = norm_name(a), norm_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    sa, sb = set(na.split()), set(nb.split())
    return min(len(sa), len(sb)) >= 2 and (sa <= sb or sb <= sa)


def dnc_ws(sh):
    return ensure_tab(sh, DNC_TAB, ["Player", "Reason", "Until (blank = always)", "Added", "By"])


def dnc_list(sh) -> list:
    """Active entries only: no 'until' date, or 'until' still in the future."""
    today = datetime.now().date().isoformat()
    out = []
    for row in dnc_ws(sh).get_all_values()[1:]:
        row = row + [""] * 5
        if row[0].strip() and (not row[2].strip() or row[2].strip() > today):
            out.append({"player": row[0].strip(), "reason": row[1].strip(),
                        "until": row[2].strip()})
    return out


def dnc_add(sh, name: str, reason: str, until: str, by: str) -> dict:
    if until:
        try:
            until = datetime.strptime(until.strip(), "%Y-%m-%d").date().isoformat()
        except ValueError:
            return {"error": "The 'until' date must look like 2027-03-01."}
    dnc_ws(sh).append_row([name, reason, until, datetime.now().date().isoformat(), by],
                          value_input_option="RAW")
    write_log(sh, [("Do not contact", name, "", "", f"{reason} (until {until or 'always'})", by)])
    return {"added": name, "reason": reason, "until": until or "always"}


def dnc_remove(sh, name: str, by: str) -> dict:
    ws = dnc_ws(sh)
    rows = ws.get_all_values()
    hits = [i for i, r in enumerate(rows[1:], start=2) if r and names_match(r[0], name)]
    if not hits:
        return {"error": f"'{name}' is not on the Do Not Contact list."}
    for i in reversed(hits):          # bottom-up so row numbers stay valid
        ws.delete_rows(i)
    write_log(sh, [("Removed from do not contact", name, "", "", "", by)])
    return {"removed": name}


def contact_ws(sh):
    return ensure_tab(sh, CONTACT_TAB, ["Date", "Player", "Phone", "Section"])


def contact_history(sh) -> list:
    out = []
    for row in contact_ws(sh).get_all_values()[1:]:
        row = row + [""] * 4
        if row[0].strip():
            out.append({"date": row[0].strip(), "player": row[1].strip(),
                        "phone": norm_phone(row[2])})
    return out


def log_contacts(sh, people: list) -> None:
    """people: [(name, phone, section)] that went out in today's email."""
    if people:
        today = datetime.now().date().isoformat()
        contact_ws(sh).append_rows([[today, n, p, s] for n, p, s in people],
                                   value_input_option="RAW")


# ---------------------------------------------------------------------------
# Message Rules tab: how the texts should be written
# ---------------------------------------------------------------------------
RULES_TAB = "Message Rules"
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def rules_ws(sh):
    return ensure_tab(sh, RULES_TAB, ["Rule", "Applies to", "Until (blank = always)", "Added", "By"],
                      [["Keep every text short, warm and casual, like a coach texting a player.",
                        "all", "", datetime.now().date().isoformat(), "default"]])


def rules_list(sh, today=None) -> list:
    """Active rules. 'Applies to' can be: all, a weekday (e.g. monday),
    or a section (weekly_regulars, regulars_slipping, first_time_campers,
    recent_campers, new_players, been_a_while).
    Weekday rules only come back on that weekday."""
    today = today or datetime.now().date()
    weekday = WEEKDAYS[today.weekday()]
    out = []
    for i, row in enumerate(rules_ws(sh).get_all_values()[1:], start=2):
        row = row + [""] * 5
        rule, applies, until = row[0].strip(), (row[1].strip().lower() or "all"), row[2].strip()
        if not rule or (until and until < today.isoformat()):
            continue
        if applies in WEEKDAYS and applies != weekday:
            continue
        out.append({"row": i, "rule": rule, "applies_to": applies, "until": until})
    return out


def rule_add(sh, rule: str, applies_to: str, until: str, by: str) -> dict:
    applies_to = (applies_to or "all").strip().lower()
    if until:
        try:
            until = datetime.strptime(until.strip(), "%Y-%m-%d").date().isoformat()
        except ValueError:
            return {"error": "The 'until' date must look like 2027-01-05."}
    rules_ws(sh).append_row([rule, applies_to, until, datetime.now().date().isoformat(), by],
                            value_input_option="RAW")
    write_log(sh, [("Message rule added", "", applies_to, "", rule, by)])
    return {"added_rule": rule, "applies_to": applies_to, "until": until or "always"}


def rule_remove(sh, text: str, by: str) -> dict:
    """Removes every rule containing `text` (case-insensitive)."""
    ws = rules_ws(sh)
    rows = ws.get_all_values()
    needle = text.strip().lower()
    hits = [i for i, r in enumerate(rows[1:], start=2) if r and needle and needle in r[0].lower()]
    if not hits:
        return {"error": f"No rule contains '{text}'."}
    removed = [rows[i - 1][0] for i in hits]
    for i in reversed(hits):
        ws.delete_rows(i)
    write_log(sh, [("Message rule removed", "", "", r, "", by) for r in removed])
    return {"removed_rules": removed}
