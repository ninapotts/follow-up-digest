"""Next Phase Soccer "Wrapped" — Instagram story images for a year in Acuity.

    python wrapped.py            # real data from Acuity (needs digest_agent/.env)
    python wrapped.py --demo     # fake data, to preview the design
    python wrapped.py --year 2026

Creates:
    wrapped_2026/business/   slides for him (includes top players by name)
    wrapped_2026/social/     slides safe to post (no player names)
    wrapped_2026/players/    one personal image per player (3+ sessions)

No money or prices are used anywhere.
"""
import argparse
import os
import random
import re
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
FONT_DIR = os.path.join(HERE, "fonts")
W, H = 1080, 1920                      # Instagram story size
MIN_PLAYER_SESSIONS = 3                # personal Wrapped only for these players
HANDLE = os.getenv("WRAPPED_HANDLE", "")   # e.g. @nextphasesoccer (optional)

# Background gradients (top color, bottom color) and an accent color.
THEMES = [
    ((14, 92, 58), (4, 20, 14), (186, 255, 90)),     # pitch green
    ((40, 22, 110), (8, 6, 30), (120, 230, 255)),    # night blue
    ((150, 30, 70), (30, 6, 20), (255, 200, 90)),    # berry
    ((10, 60, 110), (2, 14, 30), (255, 120, 90)),    # deep sea
    ((90, 40, 0), (25, 10, 0), (255, 220, 120)),     # sunset
    ((20, 20, 20), (0, 0, 0), (186, 255, 90)),       # black
]
WHITE = (255, 255, 255)
SOFT = (255, 255, 255, 170)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
          "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
FULL_MONTHS = ["January", "February", "March", "April", "May", "June", "July",
               "August", "September", "October", "November", "December"]
DAYS = ["Mondays", "Tuesdays", "Wednesdays", "Thursdays",
        "Fridays", "Saturdays", "Sundays"]


# ---------------------------------------------------------------------------
# DATA
# ---------------------------------------------------------------------------
def load_real(year: int):
    """Fetches appointments from Acuity using the agent's helpers."""
    from dotenv import load_dotenv
    load_dotenv(os.path.join(HERE, "digest_agent", ".env"))
    from digest_agent.agent import (acuity_get, appt_datetime, client_key,
                                    fetch_appointments)

    business = acuity_get("/me").get("name") or "Our Business"
    # Start a year earlier so "new player" means new in this year.
    raw = fetch_appointments(date(year - 1, 1, 1), date(year, 12, 31))
    rows = []
    for a in raw:
        dt = appt_datetime(a)
        key = client_key(a)
        if not dt or not key:
            continue
        try:
            minutes = int(a.get("duration") or 60)
        except ValueError:
            minutes = 60
        rows.append({
            "key": key,
            "name": f'{a.get("firstName", "")} {a.get("lastName", "")}'.strip(),
            "dt": dt,
            "type": (a.get("type") or "Session").strip(),
            "coach": (a.get("calendar") or "").strip(),
            "minutes": minutes,
        })
    return business, rows


def load_demo(year: int):
    """Made-up data so the design can be previewed without Acuity."""
    rng = random.Random(7)
    firsts = ["Jake", "Maria", "Liam", "Sofia", "Noah", "Emma", "Mateo", "Ava",
              "Lucas", "Mia", "Ethan", "Isla", "Leo", "Zoe", "Diego", "Lily",
              "Owen", "Chloe", "Eli", "Nora", "Max", "Ruby", "Sam", "Ella"]
    lasts = ["Garcia", "Kim", "Lopez", "Nguyen", "Smith", "Patel", "Rivera",
             "Brown", "Chen", "Davis", "Martinez", "Wilson"]
    types = [("Private Training", 5), ("Small Group Training", 4),
             ("Group Training", 3), ("Goalkeeper Training", 1),
             ("Evaluation", 1)]
    coaches = [("Coach Nick", 6), ("Coach Alex", 3), ("Coach Dani", 2)]
    players = []
    for i in range(140):
        name = f"{rng.choice(firsts)} {rng.choice(lasts)}"
        loyalty = rng.choice([1, 1, 2, 3, 5, 8, 12, 20, 30])
        players.append((f"p{i}", name, loyalty, rng.random() < 0.35))
    rows = []
    for key, name, n, existed_before in players:
        fav_type = rng.choices([t for t, _ in types], [w for _, w in types])[0]
        fav_coach = rng.choices([c for c, _ in coaches], [w for _, w in coaches])[0]
        start = rng.randint(0, 300)
        if existed_before:
            rows.append({"key": key, "name": name, "minutes": 60,
                         "dt": datetime(year - 1, rng.randint(1, 12), 10, 17),
                         "type": fav_type, "coach": fav_coach})
        day = date(year, 1, 1) + timedelta(days=start)
        for _ in range(n):
            if day.year != year:
                break
            hour = rng.choice([7, 9, 15, 16, 16, 17, 17, 17, 18, 18, 19])
            rows.append({
                "key": key, "name": name, "minutes": rng.choice([60, 60, 90]),
                "dt": datetime(day.year, day.month, day.day, hour),
                "type": fav_type if rng.random() < 0.75 else rng.choice(types)[0],
                "coach": fav_coach if rng.random() < 0.85 else rng.choice(coaches)[0],
            })
            day += timedelta(days=rng.randint(3, 14))
    return "Next Phase Soccer Training", rows


# ---------------------------------------------------------------------------
# STATS
# ---------------------------------------------------------------------------
def week_streak(dates) -> int:
    """Longest run of consecutive weeks with at least one session."""
    weeks = sorted({d.isocalendar()[:2] for d in dates})
    if not weeks:
        return 0
    as_monday = [date.fromisocalendar(y, w, 1) for y, w in weeks]
    best = run = 1
    for a, b in zip(as_monday, as_monday[1:]):
        run = run + 1 if (b - a).days == 7 else 1
        best = max(best, run)
    return best


def compute_stats(rows, year: int):
    last_day = min(date.today(), date(year, 12, 31))
    first_seen = {}
    for r in rows:
        d = r["dt"].date()
        if r["key"] not in first_seen or d < first_seen[r["key"]]:
            first_seen[r["key"]] = d
    yr = [r for r in rows if r["dt"].year == year and r["dt"].date() <= last_day]

    by_player = defaultdict(list)
    for r in yr:
        by_player[r["key"]].append(r)

    counts = {k: len(v) for k, v in by_player.items()}
    ranked = sorted(counts.values(), reverse=True)

    players = {}
    for key, sessions in by_player.items():
        n = len(sessions)
        better = sum(1 for c in ranked if c > n)
        players[key] = {
            "name": sessions[0]["name"] or "Player",
            "sessions": n,
            "hours": round(sum(s["minutes"] for s in sessions) / 60),
            "fav_type": Counter(s["type"] for s in sessions).most_common(1)[0][0],
            "fav_coach": Counter(s["coach"] for s in sessions if s["coach"]).most_common(1)[0][0]
                         if any(s["coach"] for s in sessions) else "",
            "top_month": FULL_MONTHS[Counter(s["dt"].month for s in sessions).most_common(1)[0][0] - 1],
            "first": min(s["dt"] for s in sessions).date(),
            "streak": week_streak([s["dt"].date() for s in sessions]),
            "top_pct": max(1, round(100 * (better + 1) / len(ranked))),
        }

    months = Counter(r["dt"].month for r in yr)
    weekdays = Counter(r["dt"].weekday() for r in yr)
    hours = Counter(r["dt"].hour for r in yr)
    n_players = len(by_player)
    return {
        "year": year,
        "through": last_day,
        "sessions": len(yr),
        "hours": round(sum(r["minutes"] for r in yr) / 60),
        "players": n_players,
        "new_players": sum(1 for k in by_player if first_seen[k].year == year),
        "types": Counter(r["type"] for r in yr).most_common(5),
        "months": [months.get(m, 0) for m in range(1, 13)],
        "busiest_month": FULL_MONTHS[months.most_common(1)[0][0] - 1] if months else "",
        "busiest_day": DAYS[weekdays.most_common(1)[0][0]] if weekdays else "",
        "peak_hour": hours.most_common(1)[0][0] if hours else 17,
        "coaches": Counter(r["coach"] for r in yr if r["coach"]).most_common(6),
        "came_back_pct": round(100 * sum(1 for c in counts.values() if c >= 2) / n_players) if n_players else 0,
        "ten_plus": sum(1 for c in counts.values() if c >= 10),
        "top_players": sorted(players.values(), key=lambda p: -p["sessions"])[:10],
        "player_cards": [p for p in players.values() if p["sessions"] >= MIN_PLAYER_SESSIONS],
    }


# ---------------------------------------------------------------------------
# DRAWING HELPERS
# ---------------------------------------------------------------------------
_font_cache = {}


def font(weight: str, size: int):
    key = (weight, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(os.path.join(FONT_DIR, f"Inter-{weight}.otf"), size)
    return _font_cache[key]


def background(theme):
    top, bottom, _ = theme
    img = Image.new("RGB", (W, H))
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / (H - 1)
        d.line([(0, y), (W, y)], fill=tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3)))
    # Soft decorative circles
    deco = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    dd.ellipse([W - 520, -260, W + 260, 520], fill=theme[2] + (28,))
    dd.ellipse([-300, H - 620, 420, H + 100], fill=WHITE + (14,))
    return Image.alpha_composite(img.convert("RGBA"), deco)


def fit(text: str, weight: str, size: int, max_w: int):
    """Shrinks the font until the text fits the width."""
    while size > 20:
        f = font(weight, size)
        if f.getlength(text) <= max_w:
            return f
        size -= 4
    return font(weight, size)


def draw_text(d, xy, text, f, fill=WHITE, anchor="la"):
    d.text(xy, text, font=f, fill=fill, anchor=anchor)


def wrap(text: str, f, max_w: int):
    words, lines, line = text.split(), [], ""
    for w in words:
        test = f"{line} {w}".strip()
        if f.getlength(test) <= max_w:
            line = test
        else:
            lines.append(line)
            line = w
    if line:
        lines.append(line)
    return lines


def frame(theme, business: str, year: int):
    img = background(theme).convert("RGB")
    d = ImageDraw.Draw(img, "RGBA")   # RGBA fills blend onto the RGB image
    draw_text(d, (80, 110), business.upper(), fit(business.upper(), "Bold", 30, W - 160), SOFT)
    draw_text(d, (80, 152), f"{year} WRAPPED", font("Black", 30), theme[2])
    if HANDLE:
        draw_text(d, (W // 2, H - 90), HANDLE, font("SemiBold", 30), SOFT, "mm")
    return img, d


def paragraph(d, y, text, f, fill=WHITE, max_w=W - 160, gap=1.25):
    for line in wrap(text, f, max_w):
        draw_text(d, (80, y), line, f, fill)
        y += int(f.size * gap)
    return y


def fmt(n) -> str:
    return f"{n:,}"


def hour_label(h: int) -> str:
    return f"{(h % 12) or 12} {'AM' if h < 12 else 'PM'}"


def bars(d, y, items, accent, max_w=W - 160, bar_h=96, gap=70):
    """Horizontal bar chart: items = [(label, value)]."""
    top = max(v for _, v in items) or 1
    for label, value in items:
        draw_text(d, (80, y), label, fit(label, "SemiBold", 38, max_w - 200), WHITE)
        draw_text(d, (W - 80, y), fmt(value), font("Black", 38), accent, "ra")
        y += 56
        d.rounded_rectangle([80, y, W - 80, y + bar_h // 3], radius=14, fill=(255, 255, 255, 40))
        d.rounded_rectangle([80, y, 80 + max(28, int((max_w) * value / top)), y + bar_h // 3],
                            radius=14, fill=accent)
        y += bar_h // 3 + gap
    return y


# ---------------------------------------------------------------------------
# SLIDES
# ---------------------------------------------------------------------------
def slide_intro(s, biz):
    t = THEMES[0]
    img, d = frame(t, biz, s["year"])
    draw_text(d, (W // 2, 800), str(s["year"]), font("Black", 330), t[2], "mm")
    draw_text(d, (W // 2, 1040), "WRAPPED", font("Black", 120), WHITE, "mm")
    y = 1210
    for line in wrap("A year of touches, sprints, goals and growth.", font("Medium", 46), W - 200):
        draw_text(d, (W // 2, y), line, font("Medium", 46), SOFT, "mm")
        y += 62
    return img


def slide_big(theme, biz, year, kicker, number, caption, second=None):
    img, d = frame(theme, biz, year)
    draw_text(d, (80, 640), kicker, font("Bold", 46), theme[2])
    draw_text(d, (68, 720), number, fit(number, "Black", 300, W - 140), WHITE)
    y = paragraph(d, 1080, caption, font("SemiBold", 56))
    if second:
        y += 80
        d.line([(80, y), (W - 80, y)], fill=(255, 255, 255, 60), width=3)
        y += 70
        draw_text(d, (80, y), second[0], font("Black", 150), theme[2])
        paragraph(d, y + 190, second[1], font("SemiBold", 48))
    return img


def slide_types(s, biz):
    t = THEMES[2]
    img, d = frame(t, biz, s["year"])
    draw_text(d, (80, 520), "THE MOST BOOKED", font("Bold", 46), t[2])
    paragraph(d, 590, "Your top session types", font("Black", 84))
    bars(d, 880, s["types"], t[2])
    return img


def slide_months(s, biz):
    t = THEMES[3]
    img, d = frame(t, biz, s["year"])
    draw_text(d, (80, 440), "BUSIEST MONTH", font("Bold", 46), t[2])
    draw_text(d, (68, 510), s["busiest_month"], fit(s["busiest_month"], "Black", 170, W - 140), WHITE)
    top = max(s["months"]) or 1
    base, chart_h, col = 1580, 720, (W - 160) / 12
    for i, v in enumerate(s["months"]):
        x0 = 80 + i * col + 8
        h = int(chart_h * v / top)
        color = t[2] if v == top else (255, 255, 255, 90)
        d.rounded_rectangle([x0, base - max(h, 10), x0 + col - 16, base], radius=12, fill=color)
        draw_text(d, (x0 + (col - 16) / 2, base + 50), MONTHS[i][0], font("Bold", 34), SOFT, "mm")
    paragraph(d, 1700, "Sessions booked each month", font("Medium", 40), SOFT)
    return img


def slide_when(s, biz):
    t = THEMES[4]
    img, d = frame(t, biz, s["year"])
    draw_text(d, (80, 600), "THE FIELD WAS BUSIEST ON", font("Bold", 46), t[2])
    draw_text(d, (68, 680), s["busiest_day"], fit(s["busiest_day"], "Black", 190, W - 140), WHITE)
    draw_text(d, (80, 1020), "AND THE PEAK TIME WAS", font("Bold", 46), t[2])
    draw_text(d, (68, 1100), hour_label(s["peak_hour"]), font("Black", 230), WHITE)
    paragraph(d, 1440, "That's when the most players were out training.", font("SemiBold", 50))
    return img


def slide_coaches(s, biz):
    t = THEMES[1]
    img, d = frame(t, biz, s["year"])
    draw_text(d, (80, 520), "THE COACHING STAFF", font("Bold", 46), t[2])
    paragraph(d, 590, "Sessions coached", font("Black", 84))
    bars(d, 790, s["coaches"], t[2])
    return img


def slide_top_players(s, biz):
    t = THEMES[5]
    img, d = frame(t, biz, s["year"])
    draw_text(d, (80, 420), "FOR YOUR EYES ONLY", font("Bold", 40), t[2])
    paragraph(d, 480, "Most dedicated players", font("Black", 80))
    y = 760
    for i, p in enumerate(s["top_players"], 1):
        draw_text(d, (80, y), f"{i}", font("Black", 52), t[2])
        draw_text(d, (170, y), p["name"], fit(p["name"], "Bold", 52, 640), WHITE)
        draw_text(d, (W - 80, y), f'{p["sessions"]}', font("Black", 52), WHITE, "ra")
        y += 108
    return img


def slide_outro(s, biz):
    t = THEMES[0]
    img, d = frame(t, biz, s["year"])
    paragraph(d, 720, "Thank you for an incredible", font("Black", 92))
    draw_text(d, (68, 960), str(s["year"]), font("Black", 300), t[2])
    paragraph(d, 1340, f"See you on the field in {s['year'] + 1}.", font("SemiBold", 60))
    return img


def player_card(p, s, biz, idx):
    t = THEMES[idx % len(THEMES)]
    img, d = frame(t, biz, s["year"])
    first = p["name"].split(" ")[0]
    draw_text(d, (80, 380), f"{first.upper()}'S YEAR", font("Bold", 46), t[2])
    draw_text(d, (68, 450), str(p["sessions"]), font("Black", 340), WHITE)
    paragraph(d, 830, f"sessions in {s['year']} — that's about {p['hours']} hours on the field.",
              font("SemiBold", 50))

    stats = [
        ("Favorite session", p["fav_type"]),
        ("Trained most with", p["fav_coach"]),
        ("Busiest month", p["top_month"]),
        ("Longest streak", f'{p["streak"]} week{"s" if p["streak"] != 1 else ""} in a row'),
    ]
    y = 1030
    for label, value in stats:
        if not value:
            continue
        draw_text(d, (80, y), label.upper(), font("Bold", 36), SOFT)
        draw_text(d, (80, y + 50), value, fit(value, "Black", 72, W - 160), WHITE)
        y += 172
    if p["top_pct"] <= 25:
        badge = f"TOP {p['top_pct']}% OF PLAYERS"
        f = font("Black", 44)
        bw = int(f.getlength(badge)) + 80
        d.rounded_rectangle([80, y + 20, 80 + bw, y + 110], radius=45, fill=t[2])
        draw_text(d, (80 + bw // 2, y + 66), badge, f, (10, 10, 10), "mm")
    return img


# ---------------------------------------------------------------------------
def slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", text).strip("_") or "player"


def save(img, folder, name):
    os.makedirs(folder, exist_ok=True)
    img.convert("RGB").save(os.path.join(folder, name), "PNG")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, default=date.today().year)
    ap.add_argument("--demo", action="store_true")
    args = ap.parse_args()

    biz, rows = (load_demo if args.demo else load_real)(args.year)
    s = compute_stats(rows, args.year)
    if not s["sessions"]:
        raise SystemExit(f"No sessions found in {args.year}.")

    out = os.path.join(HERE, f"wrapped_{args.year}{'_demo' if args.demo else ''}")
    shared = [
        ("01_intro", slide_intro(s, biz)),
        ("02_sessions", slide_big(THEMES[1], biz, s["year"], "THIS YEAR WE BOOKED",
                                  fmt(s["sessions"]), "training sessions",
                                  (fmt(s["hours"]), "hours of training on the field"))),
        ("03_players", slide_big(THEMES[3], biz, s["year"], "WE TRAINED",
                                 fmt(s["players"]), "different players",
                                 (fmt(s["new_players"]), "of them were brand new this year"))),
        ("04_session_types", slide_types(s, biz)),
        ("05_busiest_month", slide_months(s, biz)),
        ("06_busiest_time", slide_when(s, biz)),
        ("07_coaches", slide_coaches(s, biz)),
        ("08_loyalty", slide_big(THEMES[2], biz, s["year"], "PLAYERS WHO CAME BACK",
                                 f'{s["came_back_pct"]}%', "booked a second session or more",
                                 (fmt(s["ten_plus"]), "players trained 10+ times"))),
    ]
    for name, img in shared:
        save(img, os.path.join(out, "social"), f"{name}.png")
        save(img, os.path.join(out, "business"), f"{name}.png")
    save(slide_top_players(s, biz), os.path.join(out, "business"), "09_top_players.png")
    outro = slide_outro(s, biz)
    save(outro, os.path.join(out, "social"), "10_thank_you.png")
    save(outro, os.path.join(out, "business"), "10_thank_you.png")

    used = Counter()
    for i, p in enumerate(sorted(s["player_cards"], key=lambda p: p["name"])):
        base = slug(p["name"])
        used[base] += 1
        name = base if used[base] == 1 else f"{base}_{used[base]}"
        save(player_card(p, s, biz, i), os.path.join(out, "players"), f"{name}.png")

    print(f"{s['sessions']} sessions, {s['players']} players (through {s['through']}).")
    print(f"Saved images to {out}/ — business, social, and "
          f"{len(s['player_cards'])} player cards.")


if __name__ == "__main__":
    main()
