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


def open_sheet():
    if not SHEET_ID:
        raise RuntimeError("SHEET_ID is missing from .env / GitHub secrets")
    return client().open_by_key(SHEET_ID)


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
