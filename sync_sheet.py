"""Keeps the master Google Sheet up to date from Acuity.

    python sync_sheet.py            # DRY RUN: shows what it would change
    python sync_sheet.py --apply    # actually writes to the Sheet

For every Acuity client (last 2 years of bookings):
  - Already in the Sheet (matched by email, phone, or exact player name):
      fill in BLANK cells only: Birth Year, Current Team, Email, Phone, Acuity Name.
  - Not in the Sheet: add a new row, marked "Added By: agent <date>".
  - On the Wait List, or several possible matches: nothing is written;
      it is listed under "Needs review" for a person to decide.
"""
import os
import sys
from collections import defaultdict
from datetime import date, timedelta

from dotenv import load_dotenv

HERE = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(HERE, "digest_agent", ".env"))

from digest_agent import sheet as S  # noqa: E402
from digest_agent.agent import acuity_get, fetch_appointments  # noqa: E402

LOOKBACK_DAYS = 730

# Interest form answer -> master Sheet column (only ever fills BLANK cells).
INTEREST_TO_MASTER = {
    "birth_year": "Birth Year", "club": "Current Club", "team": "Current Team",
    "positions": "Position(s)", "limitation": "Current limitations (Parent answer)",
    "training_type": "Training Type (Interest)", "ideal_time": "Ideal Weekly Training Time",
    "goals": "6-12 month goal", "anything_else": "Anything else you'd like to share with us?",
}


def interest_answers() -> dict:
    """email / phone / player name -> master-column values from the interest form."""
    if not os.getenv("INTEREST_SHEET_ID"):
        return {}
    try:
        from digest_agent import interest as I
        _ws, _cols, responses = I.load_responses()
    except Exception as e:
        print(f"(Could not read the interest form: {e})")
        return {}
    out = {}
    for r in sorted(responses, key=lambda x: x["submitted"] or 0):   # newest answer wins
        vals = {col: r[f] for f, col in INTEREST_TO_MASTER.items() if r.get(f)}
        vals.update({f"Available: {d.upper()}": v for d, v in r["availability"].items() if v})
        for k in (S.norm_email(r["email"]), S.norm_phone(r["phone"]), "name:" + S.norm_name(r["player"])):
            if k and k != "name:":
                out[k] = vals
    return out

# Which Acuity booking-form question fills which Sheet column.
# (form name, question) -> Sheet column. Matching ignores case and spaces.
FORM_FIELDS = {
    ("Birth year", "Player's Birth Year?"): "Birth Year",
    ("Player's current team", "Club, Age, Level"): "Current Team",
}


# ---------------------------------------------------------------------------
# 1. Gather one record per Acuity client
# ---------------------------------------------------------------------------
def acuity_clients() -> list:
    today = date.today()
    appts = fetch_appointments(today - timedelta(days=LOOKBACK_DAYS), today + timedelta(days=180))
    wanted = {(S.norm_header(f), S.norm_header(q)): col for (f, q), col in FORM_FIELDS.items()}

    people = {}
    for a in sorted(appts, key=lambda a: a.get("datetime") or ""):   # oldest first
        email, phone = S.norm_email(a.get("email")), S.norm_phone(a.get("phone"))
        key = email or phone
        if not key:
            continue
        p = people.setdefault(key, {"name": "", "email": "", "phone": "", "answers": {}})
        name = f'{a.get("firstName", "")} {a.get("lastName", "")}'.strip()
        p["name"] = name or p["name"]                       # newest wins
        p["email"] = (a.get("email") or "").strip() or p["email"]
        p["phone"] = (a.get("phone") or "").strip() or p["phone"]
        for form in a.get("forms") or []:
            for v in form.get("values") or []:
                col = wanted.get((S.norm_header(form.get("name")), S.norm_header(v.get("name"))))
                if col and str(v.get("value") or "").strip():
                    p["answers"][col] = str(v["value"]).strip()   # newest answer wins

    # Acuity client notes (from the client list), matched by email or phone.
    notes = {}
    try:
        for c in acuity_get("/clients"):
            n = (c.get("notes") or "").strip()
            if n:
                for k in (S.norm_email(c.get("email")), S.norm_phone(c.get("phone"))):
                    if k:
                        notes[k] = n
    except Exception as e:  # notes are a bonus; never block the sync
        print(f"(Could not read client notes: {e})")
    for key, p in people.items():
        p["notes"] = notes.get(S.norm_email(p["email"])) or notes.get(S.norm_phone(p["phone"])) or ""
    return [p for p in people.values() if p["name"]]


# ---------------------------------------------------------------------------
# 2. Decide what to change (no writing yet)
# ---------------------------------------------------------------------------
def plan(tab: "S.Tab", wait: "S.Tab", clients: list, form: dict = None) -> dict:
    form = form or {}
    by_email, by_phone, by_name, by_last = {}, {}, defaultdict(list), defaultdict(list)
    for r, row in enumerate(tab.rows, start=2):
        e, ph, n = (S.norm_email(tab.get(row, "Email")), S.norm_phone(tab.get(row, "Phone")),
                    S.norm_name(tab.get(row, "Player Name")))
        if e:
            by_email[e] = r
        if ph:
            by_phone[ph] = r
        if n:
            by_name[n].append(r)
            by_last[n.split()[-1]].append((r, n))
    waitlisted = set()
    if wait:
        waitlisted = {S.norm_name(wait.get(row, "Player Name")) for row in wait.rows}

    fills, new_rows, review = [], [], []
    for p in clients:
        e, ph, n = S.norm_email(p["email"]), S.norm_phone(p["phone"]), S.norm_name(p["name"])
        row = by_email.get(e) or by_phone.get(ph)
        if not row:
            matches = by_name.get(n, [])
            if len(matches) > 1:
                review.append((p["name"], f"{len(matches)} rows have this name (rows {matches})"))
                continue
            row = matches[0] if matches else None

        from_form = (form.get(e) or form.get(ph) or form.get("name:" + n) or {})
        p["form_answers"] = from_form
        if row:
            values = {"Email": p["email"], "Phone": p["phone"], "Acuity Name": p["name"],
                      **from_form, **p["answers"]}
            for col, val in values.items():
                if val and tab.has(col) and not tab.get(tab.rows[row - 2], col):
                    fills.append((row, col, val, tab.get(tab.rows[row - 2], "Player Name")))
        elif n in waitlisted:
            review.append((p["name"], "On the Wait List but booking in Acuity"))
        else:
            # Same last name and same first letter (Jake / Jacob Miller)? Ask, don't add.
            parts = n.split()
            close = [(r, other) for r, other in by_last.get(parts[-1], [])
                     if parts and other[:1] == parts[0][:1]] if parts else []
            if close:
                r, other = close[0]
                review.append((p["name"], f"Possible match: row {r} ({other.title()}). "
                                          "Add their email to that row if it is the same player."))
            else:
                new_rows.append(p)
    return {"fills": fills, "new_rows": new_rows, "review": review}


# ---------------------------------------------------------------------------
# 3. Write it
# ---------------------------------------------------------------------------
def apply(sh, tab: "S.Tab", changes: dict) -> None:
    import gspread

    # Cell fills, all in one request.
    updates, log = [], []
    for row, col, val, player in changes["fills"]:
        updates.append({"range": gspread.utils.rowcol_to_a1(row, tab.col[S.norm_header(col)] + 1),
                        "values": [[val]]})
        log.append(("Filled blank", player, tab.header_text(col), "", val, "agent sync"))
    if updates:
        tab.ws.batch_update(updates, value_input_option="RAW")

    # New rows, laid out to match the header row.
    stamp = f"agent {date.today().isoformat()}"
    rows = []
    for p in changes["new_rows"]:
        row = [""] * len(tab.headers)
        values = {"Player Name": p["name"], "Email": p["email"], "Phone": p["phone"],
                  "Acuity Name": p["name"], "Added By": stamp, "Coach Notes": p["notes"],
                  **p.get("form_answers", {}), **p["answers"]}
        for col, val in values.items():
            if tab.has(col):
                row[tab.col[S.norm_header(col)]] = val
        rows.append(row)
        log.append(("Added row", p["name"], "", "", "", "agent sync"))
    if rows:
        tab.ws.append_rows(rows, value_input_option="RAW", insert_data_option="INSERT_ROWS")

    # "Needs review" items are logged once, not again every morning.
    already = {(r[1], r[2], r[5]) for r in S.log_tab(sh).get_all_values()[1:] if len(r) > 5}
    for name, why in changes["review"]:
        if ("Needs review", name, why) not in already:
            log.append(("Needs review", name, "", "", why, "agent sync"))
    S.write_log(sh, log)


def main() -> None:
    do_apply = "--apply" in sys.argv
    sh, tab = S.master()
    if do_apply:
        added = S.ensure_extra_columns(tab.ws, tab)
        if added:
            print(f"Added columns: {', '.join(added)}")
            sh, tab = S.master(sh)          # re-read with the new headers
    else:
        missing = [c for c in S.EXTRA_COLUMNS if not tab.has(c)]
        if missing:
            print(f"Would add columns: {', '.join(missing)}")
            for c in missing:                 # pretend they exist for the preview
                tab.col[S.norm_header(c)] = len(tab.headers)
                tab.headers.append(c)

    clients = acuity_clients()
    changes = plan(tab, S.waitlist(sh), clients, interest_answers())

    print(f"\n{len(clients)} Acuity clients checked against {len(tab.rows)} Sheet rows.")
    print(f"  {len(changes['fills'])} blank cells to fill")
    for row, col, val, player in changes["fills"][:15]:
        print(f"     row {row} {player}: {col} = {val}")
    print(f"  {len(changes['new_rows'])} new players to add")
    for p in changes["new_rows"][:15]:
        print(f"     + {p['name']}")
    print(f"  {len(changes['review'])} need review")
    for name, why in changes["review"][:15]:
        print(f"     ? {name}: {why}")

    if do_apply:
        apply(sh, tab, changes)
        print("\nDone. Every change is listed in the 'Change Log' tab.")
    else:
        print("\nDRY RUN: nothing was written. Run with --apply to make these changes.")


if __name__ == "__main__":
    main()
