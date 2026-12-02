#!/usr/bin/env python3
"""BuzzerBeater fetch + render logic, ported from the buzzerbeater-report
skill's bbapi_report.py. Behavior is unchanged from that script except for
persistence: the original kept two pieces of state on local disk
(reports/<team>/.last_roster.xml and investments.json), which doesn't
survive between GitHub Actions runs. Here that state lives in the same
SQLite database this module writes report snapshots into (see init_db,
load_investment_ledger/save_investment_ledger, load_prev_roster_root/
save_roster_xml) - a `state` table keyed by team_key, updated after each
successful run.
"""
import html, json, os, re, sqlite3, sys, xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
import requests
from dotenv import load_dotenv

BASE = "https://bbapi.buzzerbeater.com"
SCRIPT_DIR = Path(__file__).resolve().parent
# Fixed UTC-3 rather than a zoneinfo("America/Sao_Paulo") lookup - Brazil
# dropped DST in 2019, so this is correct, and it avoids depending on the
# system tzdata package being present (it isn't on stock Windows Python;
# not guaranteed on every CI runner either).
BRASILIA_TZ = timezone(timedelta(hours=-3))

def _parse_iso_utc(s):
    """BuzzerBeater API timestamps are UTC ("2026-11-24T22:00:00Z", sometimes
    without the Z). Returns an aware datetime, or None for date-only/blank."""
    if not s or "T" not in str(s):
        return None
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None

def local_date(s):
    """Display date in Brasília time (per Tom, 2026-11-23: every timestamp in
    the report uses his own time zone). Full API timestamps are converted
    from UTC - a 01:00 UTC entry belongs to the previous Brasília day.
    Date-only values (run dates, which are already Brasília dates) pass
    through unchanged."""
    dt = _parse_iso_utc(s)
    return dt.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d") if dt else (str(s)[:10] if s else "")

def local_datetime(s):
    dt = _parse_iso_utc(s)
    return dt.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d %H:%M") if dt else (str(s) if s else "")
TRAINING_REMINDER = "Training report not available via API - check https://buzzerbeater.com/manage/training.aspx manually."
SKILL_TAGS = ["jumpShot", "range", "outsideDef", "handling", "driving", "passing",
              "insideShot", "insideDef", "rebound", "block", "stamina", "freeThrow"]

# The training cohort itself (who + why) is Tom's own manually-reasoned selection,
# recorded as static analysis elsewhere in this report. These are just their player
# IDs, so the card rendering below can pull fresh live data for exactly those four
# each run without re-doing the selection logic. Overridden per-team by
# teams/<team_key>.json's "training_cohort".
TRAINING_COHORT_IDS = {
    "56146672": "Lauro Mendonça", "56146678": "Élder Landim",
    "56146681": "Fiorindo Valença", "55910729": "Gunnar Støen",
}
# The training focus (type + position combo) is chosen in the report itself -
# the Training Strategy tab's calculator - and applied client-side from the
# raw per-position minutes exported below. training.aspx has no API endpoint,
# so nothing here keeps its own copy of the focus.

# Trainee Score - worked out with Tom across several rounds, not derived from
# anything in the Game Manual: an "ideal trainee" has 60+ TSP (sum of the 12
# rated skills) at age 18. A season adds ~8-12 skill pops (10 as a working
# midpoint); a 19yo should start their season where an 18yo finished theirs,
# so the bar climbs by that same ~10/season - except real growth decelerates
# with age, so the bar is capped at 160 TSP (roughly what a potential-10+
# player tops out around) rather than climbing forever. TRAINEE_SCORE_POPS_SO_FAR
# is the one piece that goes stale during a season (how many pops have
# likely landed since the season's own start) - it's a team-config value
# (see teams/<team>/config.json's trainee_score_pops_so_far), not a
# constant, precisely so it can be nudged upward week by week without a
# code change.
TRAINEE_SCORE_ANCHOR_AGE = 18
TRAINEE_SCORE_START_TSP = 60
TRAINEE_SCORE_POPS_PER_SEASON = 10
TRAINEE_SCORE_CAP_TSP = 160
TRAINEE_SCORE_LOW_POTENTIAL_THRESHOLD = 6
TRAINEE_SCORE_POPS_SO_FAR = 2.5

# Season-end cash projection (Finances tab). A season has 13 Monday
# financial resets (see the Investments tab's knowledge guide - 14 weeks,
# but only 13 paydays), and nothing in the BBAPI data this report pulls
# says which of those 13 has just happened - same gap as
# TRAINEE_SCORE_POPS_SO_FAR, so it's a team-config value
# (season_weeks_remaining) rather than a constant, kept current by hand.
# None/0 means "not set yet" - the projection section says so rather than
# guessing a number.
SEASON_TOTAL_MONDAYS = 13
SEASON_WEEKS_REMAINING = None

def trainee_score(age, potential, tsp):
    """None if age/tsp aren't usable numbers. Otherwise 0-100+ (a player
    ahead of the age-scaled bar can and should score over 100 - that's a
    real signal, not a bug). Potential only matters below the low-potential
    threshold, where the score is halved - a deliberately blunt guard until
    the Max TSP/potential-ratio scaling Tom and I are still working out
    replaces it."""
    try:
        age = int(age)
        tsp = float(tsp)
    except (TypeError, ValueError):
        return None
    ideal_start = min(TRAINEE_SCORE_CAP_TSP, TRAINEE_SCORE_START_TSP + TRAINEE_SCORE_POPS_PER_SEASON * (age - TRAINEE_SCORE_ANCHOR_AGE))
    ideal_now = min(TRAINEE_SCORE_CAP_TSP, ideal_start + TRAINEE_SCORE_POPS_SO_FAR)
    if ideal_now <= 0:
        return None
    raw = tsp / ideal_now * 100
    try:
        pot = int(potential)
        if pot < TRAINEE_SCORE_LOW_POTENTIAL_THRESHOLD:
            raw *= 0.5
    except (TypeError, ValueError):
        pass
    return round(raw)

def trainee_score_html(score):
    if score is None:
        return "—"
    if score >= 90: color = "--positive"
    elif score >= 60: color = "--warning"
    else: color = "--negative"
    return f'<span style="color:var({color}); font-weight:600;">{score}</span>'

def training_threshold(age):
    try: age = int(age)
    except (TypeError, ValueError): return None
    if age <= 19: return 45
    if age <= 26: return 48
    return 40

def build_minutes_vs_money(position_minutes, roster_root):
    """Total minutes (any position) this training-week, live via boxscore.aspx,
    against salary - a gut check on whether the highest earners are actually
    playing, independent of the training-position filter above."""
    rows = []
    for p in roster_root.findall(".//player"):
        pid = p.get("id")
        name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip()
        try: salary = float(p.findtext("salary") or 0)
        except (TypeError, ValueError): salary = 0
        minutes = round(total_minutes(position_minutes.get(pid, {})))
        rows.append({"playerid": pid, "name": name, "salary": salary, "minutes": minutes})
    rows.sort(key=lambda r: -r["salary"])
    for i, r in enumerate(rows, start=1):
        r["salary_rank"] = i
    return rows[:6]

# Full potential-adjective scale, verbatim from the Game Manual (rules.aspx?nav=Nomenclature).
POTENTIAL_WORD_SCALE = {0: "announcer", 1: "bench warmer", 2: "role player", 3: "6th man",
                         4: "starter", 5: "star", 6: "allstar", 7: "perennial allstar",
                         8: "superstar", 9: "MVP", 10: "hall of famer", 11: "all-time great"}

load_dotenv(SCRIPT_DIR.parent / ".env")
load_dotenv(SCRIPT_DIR / ".env", override=True)
PLAYER_ROLES = {}
LOGIN = os.environ.get("BB_LOGIN")
CODE = os.environ.get("BB_CODE")
TEAM_KEY = "default"

CLUB_SINCE = None

def load_team_config(config_path):
    """Apply a per-team config JSON over the module-level defaults above.
    Must run before build_report()/login() - everything it touches is read
    from these globals at call time, not at import time, so reassigning here
    is safe as long as it happens first."""
    global TRAINING_COHORT_IDS
    global LOGIN, CODE, TEAM_KEY, TRAINEE_SCORE_POPS_SO_FAR, SEASON_WEEKS_REMAINING
    cfg = json.loads(Path(config_path).read_text(encoding="utf-8"))
    TRAINING_COHORT_IDS = cfg.get("training_cohort", TRAINING_COHORT_IDS)
    # Per Tom (2026-11-23): each player gets a role picked from the report's
    # Roster tab - "trainee", "role" (role player) or "locker" (locker room).
    # The page commits the full map back to this config file via the GitHub
    # API. Once it exists it replaces training_cohort: trainees ARE the
    # training cohort (skill-pop tracking, Training Strategy cards).
    global PLAYER_ROLES
    PLAYER_ROLES = cfg.get("player_roles") or {}
    if PLAYER_ROLES:
        TRAINING_COHORT_IDS = {pid: "" for pid, role in PLAYER_ROLES.items() if role == "trainee"}
    TRAINEE_SCORE_POPS_SO_FAR = cfg.get("trainee_score_pops_so_far", TRAINEE_SCORE_POPS_SO_FAR)
    SEASON_WEEKS_REMAINING = cfg.get("season_weeks_remaining", SEASON_WEEKS_REMAINING)
    TEAM_KEY = cfg.get("team_key") or Path(config_path).stem
    # Date the current manager took the club over (salary-floor grace period).
    global CLUB_SINCE
    CLUB_SINCE = cfg.get("club_since")
    # Separate env var names let one environment hold credentials for several
    # teams at once (each BuzzerBeater login owns exactly one team, so a
    # multi-team setup needs one BB_LOGIN/BB_CODE pair per team). Defaults to
    # the plain BB_LOGIN/BB_CODE so a single-team setup needs no config at all.
    LOGIN = os.environ.get(cfg.get("bb_login_env", "BB_LOGIN"))
    CODE = os.environ.get(cfg.get("bb_code_env", "BB_CODE"))
    return cfg

class BBApiError(Exception): pass

def get_xml(session, endpoint, params=None):
    resp = session.get(f"{BASE}/{endpoint}", params=params, timeout=30)
    resp.raise_for_status()
    return ET.fromstring(resp.content)

def login(session):
    if not LOGIN or not CODE:
        raise BBApiError("BB_LOGIN / BB_CODE not set.")
    root = get_xml(session, "login.aspx", {"login": LOGIN, "code": CODE})
    err = root.find("error")
    if err is not None:
        raise BBApiError(f"Login failed: {err.get('message')}")

def fetch(session, endpoint, params=None, _retried=False):
    root = get_xml(session, endpoint, params)
    err = root.find("error")
    if err is not None:
        if err.get("message") == "NotAuthorized" and not _retried:
            login(session)
            return fetch(session, endpoint, params, _retried=True)
        raise BBApiError(f"{endpoint}: {err.get('message')}")
    return root

# staff.aspx's skilllevel is a plain 1-7 index into this list - confirmed
# verbatim against the Game Manual's "Staff Skill Levels" section.
STAFF_LEVEL_WORDS = ["minimal", "basic", "competent", "advanced", "superior", "exceptional", "world-renowned"]
STAFF_TYPES = {0: "Doctor", 1: "Trainer", 2: "PR Manager"}

def fetch_staff(session):
    out = []
    for type_id, role in STAFF_TYPES.items():
        try:
            root = fetch(session, "staff.aspx", {"type": type_id})
        except (BBApiError, requests.RequestException):
            continue
        s = root.find("staff")
        if s is None:
            continue
        name = f"{s.findtext('firstName') or ''} {s.findtext('lastName') or ''}".strip()
        try: level = int(s.findtext("skilllevel"))
        except (TypeError, ValueError): level = None
        specialty = s.findtext("specialty")
        out.append({
            "role": role, "name": name,
            "level": level, "level_word": STAFF_LEVEL_WORDS[level - 1] if level and 1 <= level <= 7 else None,
            "specialty": specialty, "salary": s.findtext("salaryPrev"),
        })
    return out

def money(v):
    try: return f"{float(v):,.0f}"
    except (TypeError, ValueError): return str(v)

def signed_money(v):
    try: return f"{float(v):+,.0f}"
    except (TypeError, ValueError): return str(v)

def humanize(tag):
    return re.sub(r"(?<=[a-z])(?=[A-Z])", " ", tag).lower()

def team_name(elem):
    text = elem.findtext("teamName") if elem is not None else None
    return html.unescape(text) if text else text

def aggregate_week(week):
    initial = week.findtext("initial")
    totals = {}
    for child in week:
        if child.tag in ("initial", "final", "current"): continue
        try: totals[child.tag] = totals.get(child.tag, 0) + float(child.text)
        except (TypeError, ValueError): continue
    final = week.findtext("final")
    if final is None:
        try: final = str(float(initial) + sum(totals.values()))
        except (TypeError, ValueError): final = week.findtext("current")
    return initial, final, totals

def parse_week_items(week):
    items = []
    for child in week:
        if child.tag in ("initial", "final", "current"):
            continue
        try:
            amt = float(child.text)
        except (TypeError, ValueError):
            continue
        if amt == 0:
            continue
        items.append({"date": child.get("date", ""), "tag": child.tag, "amount": amt})
    return items


def parse_roster(root):
    players = {}
    for p in root.findall(".//player"):
        pid = p.get("id")
        if not pid: continue
        name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip()
        players[pid] = {"name": name or f"player {pid}", "salary": p.findtext("salary")}
    return players

def player_snapshot(p):
    skills = p.find("skills")
    skill_sum = None
    if skills is not None:
        vals = []
        for tag in SKILL_TAGS:
            v = skills.findtext(tag)
            try: vals.append(float(v))
            except (TypeError, ValueError): pass
        if vals: skill_sum = sum(vals)
    name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip()
    return {"name": name, "age": p.findtext("age"), "position": p.findtext("bestPosition"),
            "potential": skills.findtext("potential") if skills is not None else None,
            "salary": p.findtext("salary"), "skill_sum": skill_sum}

# Full 20-level skill-adjective scale, verbatim from the Game Manual.
SKILL_WORD_SCALE = {
    1: "atrocious", 2: "pitiful", 3: "awful", 4: "inept", 5: "mediocre",
    6: "average", 7: "respectable", 8: "strong", 9: "proficient", 10: "prominent",
    11: "prolific", 12: "sensational", 13: "tremendous", 14: "wondrous", 15: "marvelous",
    16: "prodigious", 17: "stupendous", 18: "phenomenal", 19: "colossal", 20: "legendary",
}
SKILL_DISPLAY_COLUMNS = [
    ("jumpShot", "Jump Shot"), ("range", "Jump Range"), ("outsideDef", "Outside Def."),
    ("handling", "Handling"), ("driving", "Driving"), ("passing", "Passing"),
    ("insideShot", "Inside Shot"), ("insideDef", "Inside Def."), ("rebound", "Rebounding"),
    ("block", "Shot Blocking"), ("stamina", "Stamina"), ("freeThrow", "Free Throw"),
]

# Grouping for the full-roster skill table, matching the OSP/ISP split
# already used in this report's own training doctrine. Per Tom: Driving and
# Passing are OSP (guard) skills, not unaffiliated - only Stamina and Free
# Throw don't cleanly belong to either group.
SKILL_GROUPS = [
    ("OSP", [("jumpShot", "Jump Shot"), ("range", "Jump Range"), ("outsideDef", "Outside Def."), ("handling", "Handling"),
              ("driving", "Driving"), ("passing", "Passing")]),
    ("ISP", [("insideShot", "Inside Shot"), ("insideDef", "Inside Def."), ("rebound", "Rebounding"), ("block", "Shot Blocking")]),
    ("Other", [("stamina", "Stamina"), ("freeThrow", "Free Throw")]),
]

def skill_number_only(v):
    """Colored number only, no word - the word is still available on hover via
    title, for the roster-wide table where 12 full "word (n)" labels per row
    made the table too wide to scan."""
    try: n = int(v)
    except (TypeError, ValueError): return esc(v)
    word = SKILL_WORD_SCALE.get(n)
    color = SKILL_COLOR_SCALE.get(n)
    title_attr = f' title="{esc(word)}"' if word else ""
    style = f' style="color:var({color}); font-weight:600;"' if color else ""
    return f'<span{title_attr}{style}>{n}</span>'

# Exact game colors, extracted from contentbox.css (.lev1-.lev20). Rendered
# via the --lev1..--lev20 custom properties defined in the template.
SKILL_COLOR_SCALE = {n: f"--lev{n}" for n in range(1, 21)}

# The Potential scale reuses the same 20-color ramp, but offset - per the
# manual, potential's 12 levels (0-11) map to lev5..lev17 (skipping lev14).
POTENTIAL_COLOR_LEV = {0: 5, 1: 6, 2: 7, 3: 8, 4: 9, 5: 10, 6: 11,
                        7: 12, 8: 13, 9: 15, 10: 16, 11: 17}

def skill_label(v):
    try: n = int(v)
    except (TypeError, ValueError): return esc(v)
    word = SKILL_WORD_SCALE.get(n)
    if word is None: return str(n)
    text = f'{word} ({n})'
    color = SKILL_COLOR_SCALE.get(n)
    return f'<span style="color:var({color})">{text}</span>' if color else text

def potential_label(v):
    try: n = int(v)
    except (TypeError, ValueError): return esc(v)
    word = POTENTIAL_WORD_SCALE.get(n)
    if word is None: return str(n)
    text = f'{n} &middot; {word}'
    lev = POTENTIAL_COLOR_LEV.get(n)
    return f'<span style="color:var(--lev{lev})">{text}</span>' if lev else text

def height_str(inches):
    try: inches = float(inches)
    except (TypeError, ValueError): return "—"
    ft, rem = divmod(round(inches), 12)
    cm = round(inches * 2.54)
    return f'{ft}\'{rem}" / {cm} cm'

def build_training_cohort_cards(roster_root):
    """One card per current roster player. Which of them the Training
    Strategy tab actually shows is decided client-side: the players whose
    Roster-tab role is "trainee" (see ssbbGetCandidates in
    docs/sharpshooters/index.html; roles live in the team config's
    player_roles) - per Tom (2026-11-23), so both tabs always agree."""
    cards = []
    for p in roster_root.findall(".//player"):
        pid = p.get("id")
        skills = p.find("skills")
        name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip()
        cards.append({
            "playerid": pid, "name": name, "on_roster": True,
            "position": p.findtext("bestPosition"), "age": p.findtext("age"),
            "height": p.findtext("height"), "dmi": p.findtext("dmi"), "salary": p.findtext("salary"),
            "potential": skills.findtext("potential") if skills is not None else None,
            "game_shape": skills.findtext("gameShape") if skills is not None else None,
            "experience": skills.findtext("experience") if skills is not None else None,
            "skills": {tag: {"value": skills.findtext(tag), "pop": skills.find(tag).get("pop") if skills.find(tag) is not None else None}
                       for tag in SKILL_TAGS} if skills is not None else {},
        })
    return cards

def update_skill_pop_tracking(ledger, roster_root, now_utc):
    """Reads the game's OWN live signal for this training week's change per
    skill - roster.aspx's `pop` attribute on each skill element (a signed
    delta string like "+1" or "-1", net since the current training week's
    Friday reset) - instead of diffing our own previously-observed values.
    Per Tom: our own diff missed real changes whenever the game's change
    had already landed before we ever captured a pre-change baseline (e.g.
    this tracking's very first run, or any run on a week where a pop/drop
    happened before that week's first check) - the live `pop` attribute
    doesn't have that gap, since it's the game's own record of the week's
    net change, not a diff against something we may not have observed.
    Also correctly captures drops (skills going down), which a
    strictly-increasing diff never could. Stored per (player, training
    week) in ledger["skill_pops"][pid]["weeks"][week_start] = {skill:
    delta} - a later run this same week with an updated value (say a
    second pop lands, "+1" -> "+2") overwrites the stored value for that
    week rather than double-counting, so running this daily is safe."""
    week_start = most_recent_training_week_start(now_utc).strftime("%Y-%m-%d")
    pops_state = ledger.setdefault("skill_pops", {})
    for pid, known_name in TRAINING_COHORT_IDS.items():
        p = roster_root.find(f".//player[@id='{pid}']")
        if p is None:
            continue
        skills = p.find("skills")
        if skills is None:
            continue
        name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip() or known_name
        entry = pops_state.setdefault(pid, {"name": name, "weeks": {}})
        entry["name"] = name
        week_bucket = entry.setdefault("weeks", {}).setdefault(week_start, {})
        for tag in SKILL_TAGS:
            el = skills.find(tag)
            pop_str = el.get("pop") if el is not None else None
            if not pop_str:
                continue
            try:
                delta = float(pop_str)
            except (TypeError, ValueError):
                continue
            if delta != 0:
                week_bucket[humanize(tag)] = delta

def season_start_from_schedule(schedule_root):
    """Per Tom (2026-11-25): the season starts on the Monday before the
    team's first league match (match type "league.*" - regular season or
    playoffs; not cup, friendlies, B3 or BBM). schedule.aspx returns the
    whole current season (see count_monday_resets_remaining), so its
    earliest league match is this season's first. Returns that Monday as
    YYYY-MM-DD (the match's own date if it is itself a Monday, by its UTC
    date), or None if the schedule has no league match."""
    first = None
    for m in schedule_root.findall(".//match"):
        if (m.get("type") or "").split(".")[0] != "league":
            continue
        dt = parse_bb_datetime(m.get("start", ""))
        if dt is not None and (first is None or dt < first):
            first = dt
    if first is None:
        return None
    return (first.date() - timedelta(days=first.weekday())).strftime("%Y-%m-%d")

def summarize_training_pops(ledger, now_utc, season_start=None):
    """Per Tom: "recent" should mean this training week (since the most
    recent Friday 05:00:01 UTC reset - see most_recent_training_week_start),
    not just "since the daily job last ran." Also builds a season-to-date
    per-skill breakdown for each cohort player, both derived from
    ledger["skill_pops"][pid]["weeks"] (see update_skill_pop_tracking).
    Per Tom (2026-11-25): season totals count only training weeks of the
    current season - a week counts if its Friday reset (when its pops land)
    is on/after season_start, the Monday before the first league match (see
    season_start_from_schedule). Older weeks stay in the ledger but aren't
    counted. With no season_start (no league match in the schedule), every
    tracked week counts, as before. A week that finished before
    this tracking started (2026-09-11) has no record at all (the game's own
    `pop` flag resets every Friday, so there's no way to recover it)."""
    week_start = most_recent_training_week_start(now_utc).strftime("%Y-%m-%d")
    players = []
    for pid, entry in (ledger.get("skill_pops") or {}).items():
        weeks = {wk: v for wk, v in (entry.get("weeks") or {}).items() if season_start is None or wk >= season_start}
        this_week_by_skill = weeks.get(week_start, {})
        season_by_skill = {}
        for wk_skills in weeks.values():
            for skill, delta in wk_skills.items():
                season_by_skill[skill] = season_by_skill.get(skill, 0) + delta
        players.append({
            "playerid": pid, "name": entry.get("name"),
            "this_week_pops": sum(1 for d in this_week_by_skill.values() if d > 0),
            "this_week_drops": sum(1 for d in this_week_by_skill.values() if d < 0),
            "this_week_by_skill": this_week_by_skill,
            "season_pops": sum(1 for wk in weeks.values() for d in wk.values() if d > 0),
            "season_drops": sum(1 for wk in weeks.values() for d in wk.values() if d < 0),
            "season_by_skill": season_by_skill,
        })
    players.sort(key=lambda p: (-(p["this_week_pops"] + p["this_week_drops"]), -p["season_pops"]))
    return {"week_start": week_start, "season_start": season_start, "players": players}

def build_roster_skills_table(roster_root):
    rows = []
    for p in roster_root.findall(".//player"):
        skills = p.find("skills")
        if skills is None: continue
        name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip()
        row = {"playerid": p.get("id"), "name": name, "position": p.findtext("bestPosition"),
               "age": p.findtext("age"), "potential": skills.findtext("potential")}
        tsp = 0
        tsp_ok = False
        for tag, _ in SKILL_DISPLAY_COLUMNS:
            el_text = skills.findtext(tag)
            pop = skills.find(tag).get("pop") if skills.find(tag) is not None else None
            row[tag] = {"value": el_text, "pop": pop}
            try:
                tsp += int(el_text)
                tsp_ok = True
            except (TypeError, ValueError):
                pass
        row["tsp"] = tsp if tsp_ok else None
        row["trainee_score"] = trainee_score(row["age"], row["potential"], row["tsp"]) if tsp_ok else None
        rows.append(row)
    return {"rows": rows}

# ---------------------------------------------------------------------------
# Persistence: SQLite instead of local reports/<team_key>/ files. Everything
# below replaces bbapi_report.py's load_investment_ledger/save_investment_ledger
# and the ROSTER_CACHE read/write, keeping the exact same ledger schema and
# update logic - only where it's stored changed, so an ephemeral GitHub
# Actions runner keeps full continuity across runs.
# ---------------------------------------------------------------------------

def init_db(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        team_key TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        data_json TEXT NOT NULL,
        fragments_json TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_snapshots_team_time ON snapshots(team_key, fetched_at)")
    conn.execute("""CREATE TABLE IF NOT EXISTS state (
        team_key TEXT PRIMARY KEY,
        roster_xml TEXT,
        ledger_json TEXT
    )""")
    # One row per (matchid, team) - a finished league match's team ratings,
    # indexed once and reused forever after (per Tom: don't re-fetch a
    # finished game's boxscore on every daily run just to recompute the
    # power rankings - only ever fetch matchids not already in here).
    conn.execute("""CREATE TABLE IF NOT EXISTS match_ratings (
        matchid TEXT NOT NULL,
        team_id TEXT NOT NULL,
        team_name TEXT,
        opponent_name TEXT,
        match_date TEXT,
        match_type TEXT,
        is_home INTEGER,
        team_score INTEGER,
        opp_score INTEGER,
        outside_scoring REAL,
        inside_scoring REAL,
        outside_defense REAL,
        inside_defense REAL,
        rebounding REAL,
        offensive_flow REAL,
        PRIMARY KEY (matchid, team_id)
    )""")
    # Last-observed roster (pid -> name/salary) for OTHER teams in our
    # conference - not the same as `state.roster_xml`, which only ever
    # tracks our own team. Used to detect a team's newly-appeared,
    # high-salary signing (a "big hire") by diffing against what was seen
    # here last run - see detect_big_hires.
    conn.execute("""CREATE TABLE IF NOT EXISTS opponent_rosters (
        team_id TEXT PRIMARY KEY,
        roster_json TEXT
    )""")
    # League arena benchmark (see fetch_league_arena_benchmark). boxscore.aspx
    # reports per-tier attendance but not the ticket prices that were in
    # force, so each league team's arena.aspx seats/prices are recorded once
    # per run date here - a past game is then valued at the price observed
    # on or before its date. One row per matchid in match_attendance: a
    # finished game's crowd never changes, so it's fetched once and reused.
    conn.execute("""CREATE TABLE IF NOT EXISTS league_arena_prices (
        team_id TEXT NOT NULL,
        date TEXT NOT NULL,
        seats_json TEXT NOT NULL,
        prices_json TEXT NOT NULL,
        PRIMARY KEY (team_id, date)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS match_attendance (
        matchid TEXT PRIMARY KEY,
        home_team_id TEXT NOT NULL,
        match_date TEXT,
        match_type TEXT,
        attendance_json TEXT NOT NULL
    )""")
    # League Top Players tab (see fetch_league_top_players). One row per
    # (matchid, player) - a finished league game's player box score line,
    # fetched once and reused forever after, same as match_ratings.
    # league_boxscores_fetched marks a matchid as done even if its boxscore
    # had no player lines, so it isn't re-requested every run.
    conn.execute("""CREATE TABLE IF NOT EXISTS league_player_games (
        matchid TEXT NOT NULL,
        player_id TEXT NOT NULL,
        team_id TEXT NOT NULL,
        player_name TEXT,
        match_date TEXT,
        match_type TEXT,
        stats_json TEXT NOT NULL,
        PRIMARY KEY (matchid, player_id)
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS league_boxscores_fetched (
        matchid TEXT PRIMARY KEY
    )""")
    # Cup games (see fetch_cup_games), kept apart from league_player_games so
    # cup lines never leak into the league leaderboards. One row per finished
    # cup match of ours, fetched once.
    conn.execute("""CREATE TABLE IF NOT EXISTS cup_matches (
        matchid TEXT PRIMARY KEY,
        team_id TEXT NOT NULL,
        match_date TEXT,
        match_type TEXT,
        opp_id TEXT,
        opp_name TEXT,
        is_home INTEGER,
        team_score INTEGER,
        opp_score INTEGER,
        ratings_json TEXT
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS cup_player_games (
        matchid TEXT NOT NULL,
        player_id TEXT NOT NULL,
        team_id TEXT NOT NULL,
        player_name TEXT,
        match_date TEXT,
        stats_json TEXT NOT NULL,
        PRIMARY KEY (matchid, player_id)
    )""")
    conn.commit()

def load_opponent_roster(conn, team_id):
    row = conn.execute("SELECT roster_json FROM opponent_rosters WHERE team_id=?", (team_id,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0])
    except json.JSONDecodeError:
        return None

def save_opponent_roster(conn, team_id, roster_map):
    conn.execute(
        "INSERT INTO opponent_rosters (team_id, roster_json) VALUES (?, ?) "
        "ON CONFLICT(team_id) DO UPDATE SET roster_json=excluded.roster_json",
        (team_id, json.dumps(roster_map, ensure_ascii=False)),
    )

def load_cached_match_ratings(conn, team_id, matchids):
    if not matchids:
        return {}
    placeholders = ",".join("?" for _ in matchids)
    rows = conn.execute(
        f"SELECT matchid, team_name, opponent_name, match_date, match_type, is_home, team_score, opp_score, "
        f"outside_scoring, inside_scoring, outside_defense, inside_defense, rebounding, offensive_flow "
        f"FROM match_ratings WHERE team_id = ? AND matchid IN ({placeholders})",
        [team_id, *matchids],
    ).fetchall()
    cols = ["team_name", "opponent_name", "match_date", "match_type", "is_home", "team_score", "opp_score",
            "outside_scoring", "inside_scoring", "outside_defense", "inside_defense", "rebounding", "offensive_flow"]
    return {r[0]: dict(zip(cols, r[1:])) for r in rows}

def save_match_rating(conn, matchid, team_id, rating_row):
    conn.execute(
        "INSERT OR REPLACE INTO match_ratings (matchid, team_id, team_name, opponent_name, match_date, match_type, "
        "is_home, team_score, opp_score, outside_scoring, inside_scoring, outside_defense, inside_defense, "
        "rebounding, offensive_flow) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (matchid, team_id, rating_row["team_name"], rating_row["opponent_name"], rating_row["match_date"],
         rating_row["match_type"], int(rating_row["is_home"]), rating_row["team_score"], rating_row["opp_score"],
         rating_row["outside_scoring"], rating_row["inside_scoring"], rating_row["outside_defense"],
         rating_row["inside_defense"], rating_row["rebounding"], rating_row["offensive_flow"]),
    )

def load_investment_ledger(conn, team_key):
    row = conn.execute("SELECT ledger_json FROM state WHERE team_key=?", (team_key,)).fetchone()
    if row and row[0]:
        try: ledger = json.loads(row[0])
        except json.JSONDecodeError: ledger = {}
    else:
        ledger = {}
    ledger.setdefault("player_transactions", [])
    ledger.setdefault("capex", [])
    ledger.setdefault("player_snapshots", {})
    ledger.setdefault("match_revenue", [])
    ledger.setdefault("arena_snapshots", [])
    ledger.setdefault("skill_pops", {})
    return ledger

def save_investment_ledger(conn, team_key, ledger):
    conn.execute(
        "INSERT INTO state (team_key, ledger_json) VALUES (?, ?) "
        "ON CONFLICT(team_key) DO UPDATE SET ledger_json=excluded.ledger_json",
        (team_key, json.dumps(ledger, ensure_ascii=False)),
    )
    conn.commit()

def load_prev_roster_root(conn, team_key):
    row = conn.execute("SELECT roster_xml FROM state WHERE team_key=?", (team_key,)).fetchone()
    if not row or not row[0]:
        return None
    try:
        return ET.fromstring(row[0])
    except ET.ParseError:
        return None

def save_roster_xml(conn, team_key, roster_root):
    xml_str = ET.tostring(roster_root, encoding="unicode")
    conn.execute(
        "INSERT INTO state (team_key, roster_xml) VALUES (?, ?) "
        "ON CONFLICT(team_key) DO UPDATE SET roster_xml=excluded.roster_xml",
        (team_key, xml_str),
    )
    conn.commit()

ARENA_SEAT_TIERS = ["bleachers", "lowerTier", "courtside", "luxury"]

def arena_snapshot(arena_root, run_date):
    seats_el = arena_root.find(".//seats")
    if seats_el is None: return None
    seats, prices = {}, {}
    for tier in ARENA_SEAT_TIERS:
        el = seats_el.find(tier)
        if el is None: continue
        try: seats[tier] = int(el.text)
        except (TypeError, ValueError): continue
        try: prices[tier] = float(el.get("price"))
        except (TypeError, ValueError): continue
    if not seats: return None
    return {"date": run_date, "seats": seats, "prices": prices, "total_seats": sum(seats.values())}

CAPEX_TAGS = {"arenaExpansion": "Arena expansion"}

def _parse_date(d):
    try: return datetime.strptime(d[:10], "%Y-%m-%d")
    except (TypeError, ValueError): return None

def update_investment_ledger(ledger, economy_root, roster_root, arena_root, run_date, our_team_id):
    name_by_id = {p.get("id"): player_snapshot(p) for p in roster_root.findall(".//player") if p.get("id")}

    seen_txn = {(t["date"], t["playerid"], t["amount"]) for t in ledger["player_transactions"]}
    seen_capex = {(c["date"], c["tag"], c["amount"]) for c in ledger["capex"]}
    seen_matchrev = {m["matchid"] for m in ledger["match_revenue"]}

    for week in economy_root.findall(".//lastWeek") + economy_root.findall(".//thisWeek"):
        for el in week.findall("transfer"):
            pid = el.get("playerid")
            date = el.get("date", "")
            try: amount = float(el.text)
            except (TypeError, ValueError): continue
            key = (date, pid, amount)
            if key in seen_txn: continue
            seen_txn.add(key)
            snap = name_by_id.get(pid)
            ledger["player_transactions"].append({
                "date": date, "playerid": pid, "amount": amount,
                "name": snap["name"] if snap else ledger.get("player_snapshots", {}).get(pid, {}).get("latest", {}).get("name", f"player {pid}"),
            })
        for tag, label in CAPEX_TAGS.items():
            for el in week.findall(tag):
                date = el.get("date", "")
                try: amount = float(el.text)
                except (TypeError, ValueError): continue
                key = (date, tag, amount)
                if key in seen_capex: continue
                seen_capex.add(key)
                ledger["capex"].append({"date": date, "tag": tag, "label": label, "amount": amount})
        for el in week.findall("matchRevenue"):
            matchid = el.get("matchid")
            date = el.get("date", "")
            try: amount = float(el.text)
            except (TypeError, ValueError): continue
            if amount <= 0 or matchid in seen_matchrev: continue
            seen_matchrev.add(matchid)
            ledger["match_revenue"].append({"matchid": matchid, "date": date, "amount": amount})

    # Players this team drafted itself (roster.aspx's teamDrafted == our own
    # id) never show up in economy.aspx's transfer log - there's no purchase
    # to record. Per Tom, they should still appear in the investments table,
    # just at $0 acquisition cost, rather than being silently omitted. Only
    # added once per player (seen_any_buy/seen_drafted guards), so this
    # doesn't re-fire (or overwrite a real purchase) on every run.
    seen_any_buy = {t["playerid"] for t in ledger["player_transactions"] if t["amount"] < 0}
    seen_drafted = {t["playerid"] for t in ledger["player_transactions"] if t.get("acquisition") == "drafted"}
    for pid, snap in name_by_id.items():
        if pid in seen_any_buy or pid in seen_drafted:
            continue
        p = roster_root.find(f".//player[@id='{pid}']")
        if p is None or p.findtext("teamDrafted") != our_team_id:
            continue
        ledger["player_transactions"].append({
            "date": run_date, "playerid": pid, "amount": 0.0,
            "name": snap["name"], "acquisition": "drafted",
        })

    if arena_root is not None:
        snap = arena_snapshot(arena_root, run_date)
        if snap is not None:
            last = ledger["arena_snapshots"][-1] if ledger["arena_snapshots"] else None
            if last is None or last["seats"] != snap["seats"] or last["prices"] != snap["prices"]:
                ledger["arena_snapshots"].append(snap)

    for pid, snap in name_by_id.items():
        entry = ledger["player_snapshots"].setdefault(pid, {})
        if "baseline" not in entry:
            entry["baseline"] = {**snap, "date": run_date}
        entry["latest"] = {**snap, "date": run_date}

    record_weekly_salary_payments(ledger, name_by_id)

    return ledger

def most_recent_monday_reset(now_utc):
    """The economy week - and, per Tom, the actual salary payment - resets
    Monday, at the same 05:00:01 UTC time observed for other weekly resets
    in this report (see most_recent_training_week_start's Friday reset)."""
    days_since_monday = now_utc.weekday()  # Mon=0 ... Sun=6
    candidate = now_utc.replace(hour=5, minute=0, second=1, microsecond=0) - timedelta(days=days_since_monday)
    if candidate > now_utc:
        candidate -= timedelta(days=7)
    return candidate

def next_monday_reset(dt):
    """First Monday 05:00:01 UTC reset strictly after dt."""
    days_until_monday = (7 - dt.weekday()) % 7
    candidate = dt.replace(hour=5, minute=0, second=1, microsecond=0) + timedelta(days=days_until_monday)
    if candidate <= dt:
        candidate += timedelta(days=7)
    return candidate

def count_monday_resets_remaining(now_utc, season_end_utc):
    """How many Monday economy-week resets - the season-end cash
    projection's unit of "a week remaining" - fall between now and the
    season's last currently-scheduled match. Per Tom: derived from the
    schedule itself (schedule.aspx returns the whole season, not just a
    handful of upcoming fixtures), not a hand-maintained config value."""
    if season_end_utc is None or season_end_utc <= now_utc:
        return 0
    count = 0
    candidate = next_monday_reset(now_utc)
    while candidate <= season_end_utc:
        count += 1
        candidate += timedelta(days=7)
    return count

def parse_bb_datetime(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None

def record_weekly_salary_payments(ledger, name_by_id):
    """Salaries are paid once a week, on the Monday reset - not continuously
    day by day. Each player gets one ledger["player_snapshots"][pid]
    ["salary_payments"] entry per Monday since their acquisition date (the
    matching buy/drafted transaction in ledger["player_transactions"]),
    recorded at THAT week's observed salary - so a later raise or
    skill-driven salary change doesn't retroactively change what earlier
    weeks are recorded as having cost, unlike a single running total
    recomputed from today's salary would. A week this job didn't run for
    gets backfilled using the salary observed on the run that catches up,
    same limitation any accrual scheme has for a week never actually
    observed - including everything before this ledger started tracking,
    where the acquisition date itself may already be an estimate (see the
    "(estimated)" rows in the investments table)."""
    current_monday = most_recent_monday_reset(datetime.now(timezone.utc)).strftime("%Y-%m-%d")
    for pid, snap in name_by_id.items():
        entry = ledger["player_snapshots"].setdefault(pid, {})
        payments = entry.setdefault("salary_payments", [])
        paid = {p["date"] for p in payments}
        if current_monday in paid:
            continue
        txn = next((t for t in ledger["player_transactions"]
                    if t["playerid"] == pid and (t["amount"] < 0 or t.get("acquisition") == "drafted")), None)
        acquired_dt = _parse_date(txn["date"]) if txn else _parse_date(entry.get("baseline", {}).get("date"))
        current_monday_dt = _parse_date(current_monday)
        if acquired_dt is None or current_monday_dt is None:
            continue
        offset = (7 - acquired_dt.weekday()) % 7  # days from acquisition to the next Monday (0 if already Monday)
        monday = acquired_dt + timedelta(days=offset)
        salary = float(snap.get("salary") or 0)
        while monday <= current_monday_dt:
            mstr = monday.strftime("%Y-%m-%d")
            if mstr not in paid:
                payments.append({"date": mstr, "amount": salary})
                paid.add(mstr)
            monday += timedelta(days=7)

def build_investments_summary(ledger):
    buys = [t for t in ledger["player_transactions"] if t["amount"] < 0 or t.get("acquisition") == "drafted"]
    sells = [t for t in ledger["player_transactions"] if t["amount"] > 0]
    total_buys = sum(-t["amount"] for t in buys)
    total_sells = sum(t["amount"] for t in sells)
    total_capex = sum(-c["amount"] for c in ledger["capex"])
    rows = []
    for t in sorted(buys, key=lambda t: -(-t["amount"])):
        pid = t["playerid"]
        snap = ledger["player_snapshots"].get(pid, {})
        baseline, latest = snap.get("baseline"), snap.get("latest")
        sale = next((s for s in sells if s["playerid"] == pid), None)
        price = -t["amount"] or 0.0  # avoid "-0" from a $0 drafted-player row
        payments = snap.get("salary_payments", [])
        salary_paid = sum(p["amount"] for p in payments)
        tco = price + salary_paid
        # TCO/week: weeks owned = actual Monday salary payments recorded so
        # far (floored at 1), not a fractional day count - matches how
        # salary is really paid (see record_weekly_salary_payments), so a
        # player acquired mid-week doesn't get an inflated rate before their
        # first payday has even happened.
        weeks_owned = max(len(payments), 1)
        tco_per_week = tco / weeks_owned
        skill_now = latest.get("skill_sum") if latest else None
        tco_per_skill = (tco / skill_now) if skill_now else None
        rows.append({"name": t["name"], "playerid": pid, "date": t["date"], "price": price,
                     "salary_paid": salary_paid, "tco": tco, "tco_per_week": tco_per_week,
                     "skill_now": skill_now, "tco_per_skill": tco_per_skill, "baseline": baseline,
                     "latest": latest, "sale": sale, "acquisition": t.get("acquisition"), "payments": payments})
    return {"rows": rows, "total_buys": total_buys, "total_sells": total_sells,
            "total_capex": total_capex, "capex": list(ledger["capex"]), "count": len(rows)}

def build_arena_investment_summary(ledger):
    snapshots = sorted(ledger["arena_snapshots"], key=lambda s: s["date"])
    revenue = sorted(ledger["match_revenue"], key=lambda m: m["date"])
    regimes = []
    for i, snap in enumerate(snapshots):
        start = snap["date"]
        end = snapshots[i + 1]["date"] if i + 1 < len(snapshots) else None
        regimes.append({"snapshot": snap, "start": start, "end": end, "matches": []})
    pre_tracking = []
    for m in revenue:
        placed = False
        for regime in reversed(regimes):
            if m["date"][:10] >= regime["start"][:10] and (regime["end"] is None or m["date"][:10] < regime["end"][:10]):
                regime["matches"].append(m)
                placed = True
                break
        if not placed:
            pre_tracking.append(m)
    for regime in regimes:
        ms = regime["matches"]
        regime["count"] = len(ms)
        regime["total"] = sum(m["amount"] for m in ms)
        regime["avg"] = regime["total"] / len(ms) if ms else None
        regime["max_sellout"] = sum(n * regime["snapshot"]["prices"].get(tier, 0)
                                     for tier, n in regime["snapshot"]["seats"].items())
    for i, regime in enumerate(regimes):
        prev_avg = regimes[i - 1]["avg"] if i > 0 else None
        regime["delta_vs_prev"] = (regime["avg"] - prev_avg) if (regime["avg"] is not None and prev_avg is not None) else None
    pre_avg = (sum(m["amount"] for m in pre_tracking) / len(pre_tracking)) if pre_tracking else None
    return {"regimes": regimes, "pre_tracking": pre_tracking, "pre_tracking_avg": pre_avg,
            "pre_tracking_count": len(pre_tracking)}

def extract_data(conn, team_key, teaminfo, roster, economy, schedule, standings, arena, our_team_id, position_minutes, staff_list):
    team = teaminfo.find(".//team")
    data = {
        "now": datetime.now(BRASILIA_TZ).strftime("%Y-%m-%d %H:%M"),
        "team": {"id": our_team_id, "name": team_name(team) or our_team_id if team is not None else our_team_id,
                 "owner": team.findtext("owner") if team is not None else None,
                 "league": team.find("league").text if team is not None and team.find("league") is not None else None},
        "economy": {"weeks": []}, "schedule": {"upcoming": [], "recent": []},
        "standings": {"found": False, "rows": []}, "roster": {},
    }
    transactions = []
    for label, tag in (("Last week", "lastWeek"), ("This week", "thisWeek")):
        week = economy.find(f".//{tag}")
        if week is None: continue
        initial, final, totals = aggregate_week(week)
        data["economy"]["weeks"].append({"label": label, "initial": initial, "final": final, "totals": totals})
        for item in parse_week_items(week):
            item["week_label"] = label
            transactions.append(item)
    data["economy"]["transactions"] = transactions
    ledger = load_investment_ledger(conn, team_key)
    ledger = update_investment_ledger(ledger, economy, roster, arena, data["now"][:10], our_team_id)
    now_utc = datetime.now(timezone.utc)
    update_skill_pop_tracking(ledger, roster, now_utc)
    save_investment_ledger(conn, team_key, ledger)
    data["training_pops"] = summarize_training_pops(ledger, now_utc, season_start_from_schedule(schedule))
    data["investments"] = build_investments_summary(ledger)
    data["investments"]["arena"] = build_arena_investment_summary(ledger)
    current_roster_ids = {p.get("id") for p in roster.findall(".//player") if p.get("id")}
    for row in data["investments"]["rows"]:
        row["on_roster"] = row["playerid"] in current_roster_ids
    data["roster_skills"] = build_roster_skills_table(roster)
    data["training_cards"] = build_training_cohort_cards(roster)
    data["training_cohort_default"] = list(TRAINING_COHORT_IDS.keys())
    data["player_roles"] = dict(PLAYER_ROLES)
    # Raw per-player, per-position weekly minutes - the report page applies
    # whichever training combo is selected in its calculator to these, so
    # training minutes and Clears/Short status are only ever computed client-side.
    data["position_minutes"] = position_minutes
    data["staff"] = staff_list
    data["minutes_vs_money"] = build_minutes_vs_money(position_minutes, roster)
    arena_snap = arena_snapshot(arena, data["now"][:10])
    if arena_snap:
        arena_snap["max_sellout"] = sum(n * arena_snap["prices"].get(tier, 0) for tier, n in arena_snap["seats"].items())
    data["arena_live"] = arena_snap
    matches = schedule.findall(".//match")
    upcoming, recent = [], []
    next_league_opponent_id = None
    for m in sorted(matches, key=lambda m: m.get("start", "")):
        start = m.get("start", "")
        away, home = m.find("awayTeam"), m.find("homeTeam")
        away_name = team_name(away) or "?"
        home_name = team_name(home) or "?"
        away_id = away.get("id") if away is not None else None
        home_id = home.get("id") if home is not None else None
        away_score = away.findtext("score") if away is not None else None
        home_score = home.findtext("score") if home is not None else None
        row = {"start": start, "away": away_name, "home": home_name, "type": m.get("type")}
        if away_score is not None and home_score is not None:
            recent.append({**row, "away_score": away_score, "home_score": home_score})
        else:
            upcoming.append(row)
            # First not-yet-played league (regular season or playoff) match
            # involving us, in schedule order - used to highlight "next
            # league opponent" in the power rankings table even when
            # they're outside the top group. Per Tom: not friendlies/cup/
            # B3/etc., which aren't real league form.
            if (next_league_opponent_id is None and our_team_id in (away_id, home_id)
                    and (m.get("type") or "").split(".")[0] == "league"):
                next_league_opponent_id = home_id if away_id == our_team_id else away_id
    data["schedule"]["upcoming"] = sorted(upcoming, key=lambda r: r["start"])[:5]
    data["schedule"]["recent"] = sorted(recent, key=lambda r: r["start"])[-5:]
    data["next_league_opponent_id"] = next_league_opponent_id
    # Season-end cash projection needs "how many Monday resets are left" -
    # derived from the full match list above (schedule.aspx returns the
    # whole season, not just the handful of upcoming fixtures kept for
    # display), not a hand-maintained config value.
    last_match_dt = max((parse_bb_datetime(m.get("start", "")) for m in matches), default=None, key=lambda d: d or datetime.min.replace(tzinfo=timezone.utc))
    now_utc = datetime.now(timezone.utc)
    data["season"] = {
        "last_match_date": last_match_dt.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d") if last_match_dt else None,
        "weeks_remaining": count_monday_resets_remaining(now_utc, last_match_dt) if last_match_dt else None,
    }
    for conf in standings.findall(".//conference"):
        teams = conf.findall("team")
        if any(t.get("id") == our_team_id for t in teams):
            for i, t in enumerate(teams, start=1):
                try: diff = int(t.findtext("pf")) - int(t.findtext("pa"))
                except (TypeError, ValueError): diff = None
                data["standings"]["rows"].append({"rank": i, "id": t.get("id"), "name": team_name(t), "wins": t.findtext("wins"),
                                                     "losses": t.findtext("losses"), "diff": diff,
                                                     "is_us": t.get("id") == our_team_id})
            data["standings"]["found"] = True
            break
    division_rows = []
    for conf in standings.findall(".//conference"):
        for t in conf.findall("team"):
            try: diff = int(t.findtext("pf")) - int(t.findtext("pa"))
            except (TypeError, ValueError): diff = None
            division_rows.append({"id": t.get("id"), "name": team_name(t), "wins": t.findtext("wins"), "losses": t.findtext("losses"),
                                   "diff": diff, "is_us": t.get("id") == our_team_id})
    division_rows_ranked = sorted((r for r in division_rows if r["diff"] is not None), key=lambda r: -r["diff"])
    for i, r in enumerate(division_rows_ranked, start=1):
        r["diff_rank"] = i
    data["division_rows"] = division_rows_ranked
    current = parse_roster(roster)
    data["roster"]["size"] = len(current)
    prev_root = load_prev_roster_root(conn, team_key)
    if prev_root is not None:
        prev = parse_roster(prev_root)
        data["roster"]["baseline"] = False
        data["roster"]["added"] = [current[pid]["name"] for pid in current if pid not in prev]
        data["roster"]["removed"] = [prev[pid]["name"] for pid in prev if pid not in current]
    else:
        data["roster"]["baseline"] = True
        data["roster"]["added"] = []
        data["roster"]["removed"] = []

    # Season-end projection, computed once here (not at render time) so its
    # numeric result is itself persisted in this snapshot's data_json - that
    # lets tomorrow's run diff against it to show "projection moved by $X
    # since yesterday" without needing a separate history table.
    data["projection"] = compute_season_projection(data)
    prev_row = conn.execute(
        "SELECT data_json FROM snapshots WHERE team_key = ? ORDER BY id DESC LIMIT 1", (team_key,)
    ).fetchone()
    if prev_row:
        try:
            prev_data = json.loads(prev_row[0])
        except json.JSONDecodeError:
            prev_data = None
        if prev_data:
            prev_proj = (prev_data.get("projection") or {}).get("projected_primary")
            if prev_proj is not None and data["projection"].get("projected_primary") is not None:
                data["projection"]["prev_primary"] = prev_proj
                data["projection"]["change_vs_prev"] = data["projection"]["projected_primary"] - prev_proj

    return data

def sorted_totals(totals):
    return [(cat, amt) for cat, amt in sorted(totals.items(), key=lambda kv: -abs(kv[1])) if amt]

def render_text(data):
    lines = [f"BuzzerBeater Weekly Report - {data['now']}", "=" * 40, "", "TEAM INFO"]
    team = data["team"]
    lines.append(f"  Team: {team['name']}")
    if team["owner"]: lines.append(f"  Owner: {team['owner']}")
    if team["league"]: lines.append(f"  League: {team['league']}")
    lines += ["", "FINANCES"]
    if data["economy"]["weeks"]:
        for week in data["economy"]["weeks"]:
            lines.append(f"  {week['label']}: {money(week['initial'])} -> {money(week['final'])}")
            for cat, amt in sorted_totals(week["totals"]):
                lines.append(f"    {humanize(cat)}: {signed_money(amt)}")
    else: lines.append("  (no economy data found)")
    lines += ["", "SCHEDULE"]
    sched = data["schedule"]
    if sched["upcoming"] or sched["recent"]:
        if sched["upcoming"]:
            lines.append("  Upcoming:")
            for r in sched["upcoming"]: lines.append(f"    {r['start']}  {r['away']} @ {r['home']}")
        if sched["recent"]:
            lines.append("  Recent results:")
            for r in sched["recent"]: lines.append(f"    {r['start']}  {r['away']} @ {r['home']}  ({r['away_score']}-{r['home_score']})")
    else: lines.append("  (no matches found)")
    lines += ["", "STANDINGS"]
    if data["standings"]["found"]:
        lines.append("  Standings (your conference):")
        for row in data["standings"]["rows"]:
            marker = "  <-- you" if row["is_us"] else ""
            lines.append(f"    {row['rank']}. {row['name']} ({row['wins']}-{row['losses']}){marker}")
    else: lines.append("  (could not locate your team in the standings response)")
    lines += ["", "ROSTER CHANGES"]
    roster = data["roster"]
    lines.append(f"  Roster size: {roster['size']} players")
    if roster["baseline"]: lines.append("  (no previous roster cached - this is the baseline run)")
    else:
        if roster["added"]: lines.append(f"  New on roster: {', '.join(roster['added'])}")
        if roster["removed"]: lines.append(f"  No longer on roster: {', '.join(roster['removed'])}")
        if not (roster["added"] or roster["removed"]): lines.append("  No roster changes since last run.")
    lines += ["", TRAINING_REMINDER]
    return "\n".join(lines)

AUTO_MARKERS = ["META", "OVERVIEW_STATS", "RECOMMENDATIONS", "INVESTMENTS", "ROSTER_SKILLS", "ROSTER_BY_POSITION",
                "TRAINING_CARDS", "TRANSACTION_LEDGER", "FINANCE_WEEKLY", "SEASON_PROJECTION",
                "ROSTER_CHANGES", "STAFF", "MINUTES_VS_MONEY", "ARENA_GLANCE", "ARENA_PRICE_BARS",
                "LEAGUE_ARENAS", "NEXT_GAME", "LEAGUE_TOP_PLAYERS", "GAME_SHAPE", "SALARY_FLOOR",
                "PROMOTION_RACE"]

def esc(v):
    return html.escape(str(v)) if v is not None else ""

def money_html(v):
    try: v = float(v)
    except (TypeError, ValueError): return esc(v)
    if v == 0: v = 0.0  # avoid "-0" from formatting a -0.0 (e.g. a $0 drafted-player row)
    return f"-${abs(v):,.0f}" if v < 0 else f"${v:,.0f}"

def info_tip(content_html):
    """A small (i) icon that shows `content_html` (already-built HTML, tags
    and all) as a hover/focus tooltip - per Tom, the old always-visible
    "Calculated"/"[Inference]" caveat paragraphs under a section read as
    clutter; the methodology explanation should be one click/hover away
    from the section's own title instead of sitting in the main flow.
    tabindex="0" + :focus-within (see index.html's .info-tip CSS) makes
    this reachable by keyboard and by tapping on a touch device, not just
    mouse hover."""
    return (f'<span class="info-tip" tabindex="0" role="note" aria-label="About this section">'
            f'&#9432;<span class="tip-bubble">{content_html}</span></span>')

def finance_card_html(week):
    rows = sorted_totals(week["totals"])
    revenue = [(cat, amt) for cat, amt in rows if amt > 0]
    expenses = [(cat, amt) for cat, amt in rows if amt < 0]

    def money_signed(amt):
        return signed_money(amt).replace("+", "+$").replace("-", "-$")

    def section(title, items, cls):
        if not items:
            body = '<tr><td colspan="2" class="sub">none</td></tr>'
            subtotal_str = "$0"
        else:
            body = "".join(f'<tr><td>{esc(humanize(cat))}</td><td class="num {cls}">{money_signed(amt)}</td></tr>' for cat, amt in items)
            subtotal_str = money_signed(sum(amt for _, amt in items))
        return (f'<div class="eyebrow" style="margin:10px 0 6px;">{title}</div>'
                f'<table style="min-width:0;"><tbody>{body}'
                f'<tr class="total"><td>Subtotal</td><td class="num {cls}">{subtotal_str}</td></tr></tbody></table>')

    try:
        net = float(week["final"]) - float(week["initial"])
        net_str = f'{"+$" if net >= 0 else "-$"}{abs(net):,.0f}'
        net_class = "credit" if net >= 0 else "debit"
    except (TypeError, ValueError): net_str, net_class = "N/A", ""
    return (
        f'<div class="card"><div class="eyebrow" style="margin-bottom:4px;">{esc(week["label"])} · '
        f'{money_html(week["initial"])} &rarr; {money_html(week["final"])}</div>'
        + section("Revenue", revenue, "credit")
        + section("Expenses", expenses, "debit")
        + f'<table style="min-width:0; margin-top:6px;"><tbody><tr class="total"><td>Net change</td><td class="num {net_class}">{net_str}</td></tr></tbody></table>'
        + '</div>'
    )

def auto_transaction_ledger_html(data):
    weeks_by_label = {w["label"]: w for w in data["economy"]["weeks"]}
    txns_by_label = {}
    for t in data["economy"]["transactions"]:
        txns_by_label.setdefault(t["week_label"], []).append(t)

    blocks = []
    for label in ("This week", "Last week"):
        week = weeks_by_label.get(label)
        if not week:
            continue
        items = txns_by_label.get(label, [])
        rows = "".join(
            '<tr><td>' + esc(local_date(t["date"])) + '</td><td>' + esc(humanize(t["tag"])) + '</td>'
            '<td class="num ' + ("credit" if t["amount"] >= 0 else "debit") + '">'
            + signed_money(t["amount"]).replace("+", "+$").replace("-", "-$") + '</td></tr>'
            for t in reversed(items)
        )
        variance_html = ""
        try:
            week_change = float(week["final"]) - float(week["initial"])
            item_sum = sum(t["amount"] for t in items)
            variance = week_change - item_sum
        except (TypeError, ValueError):
            variance = None
        if variance is not None and abs(variance) >= 1:
            variance_html = (
                '<p class="block-note" style="margin-top:8px;">'
                '<span class="tag tag-rec">[Inference]</span> Itemized rows above sum to '
                + signed_money(item_sum).replace("+", "+$").replace("-", "-$") + ', but the official '
                'opening/closing balance implies ' + signed_money(week_change).replace("+", "+$").replace("-", "-$")
                + ' &mdash; a ' + money_html(abs(variance)) + ' gap the API doesn\'t break into any category. '
                'Worth checking the in-game ledger directly if this matters.</p>'
            )
        blocks.append(
            '<div class="card" style="margin-bottom:16px;">'
            '<div class="eyebrow" style="margin-bottom:8px;">' + esc(label) + ' &middot; ' + money_html(week['initial']) + ' &rarr; ' + money_html(week['final']) + '</div>'
            '<div class="tbl-scroll"><table><thead><tr><th class="sortable" data-col="0">Date</th>'
            '<th class="sortable" data-col="1">Transaction</th><th class="num sortable" data-col="2">Amount</th></tr></thead>'
            '<tbody>' + (rows if rows else '<tr><td colspan="3" class="sub">no itemized transactions</td></tr>') + '</tbody></table></div>'
            + variance_html + '</div>'
        )
    return "".join(blocks) if blocks else '<p class="block-note">No economy data returned.</p>'


def auto_meta_html(data):
    return f'<span class="auto-badge">Auto-updated</span> {esc(data["now"])} <span class="sub">(Bras&iacute;lia time)</span>'

def auto_overview_stats_html(data):
    weeks = data["economy"]["weeks"]
    this_week = next((w for w in weeks if w["label"] == "This week"), None)
    cash_now = this_week["final"] if this_week else None
    try: cash_val = float(cash_now)
    except (TypeError, ValueError): cash_val = None
    try: net_change = float(this_week["final"]) - float(this_week["initial"]) if this_week else None
    except (TypeError, ValueError): net_change = None
    record_row = next((r for r in data["standings"]["rows"] if r["is_us"]), None)
    total_teams = len(data["standings"]["rows"])
    next_game = data["schedule"]["upcoming"][0] if data["schedule"]["upcoming"] else None
    cash_class = "neg" if (cash_val is not None and cash_val < 0) else ""
    net_class = "pos" if (net_change is not None and net_change >= 0) else "neg"
    net_str = signed_money(net_change).replace("+", "+$").replace("-", "-$") if net_change is not None else "N/A"
    record_str = f"{record_row['wins']}-{record_row['losses']}" if record_row else "N/A"
    record_foot = f"rank {record_row['rank']} of {total_teams} in conference" if record_row else "not found"
    next_game_str = f"{esc(next_game['away'])} @ {esc(next_game['home'])}" if next_game else "none scheduled"
    next_game_foot = (local_datetime(next_game["start"]) + " (Bras&iacute;lia time)") if next_game else ""
    return (f'<div class="stat-row" style="margin-top:12px;">'
            f'<div class="stat-card {"alert" if cash_class == "neg" else ""}"><div class="label">Cash on hand</div>'
            f'<div class="value {cash_class}">{money_html(cash_now) if cash_now is not None else "N/A"}</div>'
            f'<div class="foot">as of {esc(data["now"])} (Bras&iacute;lia time)</div></div>'
            f'<div class="stat-card"><div class="label">This week\'s net change</div>'
            f'<div class="value {net_class}">{net_str}</div><div class="foot">all confirmed income &amp; expenses</div></div>'
            f'<div class="stat-card"><div class="label">League record</div><div class="value">{esc(record_str)}</div>'
            f'<div class="foot">{esc(record_foot)}</div></div>'
            f'<div class="stat-card"><div class="label">Next game</div>'
            f'<div class="value" style="font-size:16px;">{next_game_str}</div><div class="foot">{esc(next_game_foot)}</div></div></div>')

def auto_recommendations_html(data):
    weeks = data["economy"]["weeks"]
    this_week = next((w for w in weeks if w["label"] == "This week"), None)
    cash_now = this_week["final"] if this_week else None
    try: cash_val = float(cash_now)
    except (TypeError, ValueError): cash_val = None
    try: net_change = float(this_week["final"]) - float(this_week["initial"]) if this_week else None
    except (TypeError, ValueError): net_change = None
    items = []
    if cash_val is not None and cash_val < 0:
        items.append((True, "Cash balance is negative", "Current balance is <b class=\"mono\" style=\"color:var(--negative)\">" + money_html(cash_now) + "</b>. Hold off on any new spending — bids, signings, staff changes — until this recovers."))
    if net_change is not None:
        if net_change < 0:
            items.append((False, "Expenses outpaced income this week", "Net change: <b class=\"mono\" style=\"color:var(--negative)\">-" + money_html(abs(net_change)) + "</b>, balance now " + money_html(cash_now) + "."))
        else:
            items.append((False, "Cash position improved this week", "Net change: <b class=\"mono\" style=\"color:var(--positive)\">+" + money_html(net_change) + "</b>, balance now " + money_html(cash_now) + "."))
    roster = data["roster"]
    if not roster["baseline"]:
        if roster["added"]:
            items.append((False, "New roster additions", "Newly listed: " + esc(", ".join(roster["added"])) + ". Worth watching their early minutes as they integrate."))
        if roster["removed"]:
            items.append((False, "Players left the roster", "No longer listed: " + esc(", ".join(roster["removed"])) + "."))
    record_row = next((r for r in data["standings"]["rows"] if r["is_us"]), None)
    total_teams = len(data["standings"]["rows"])
    if record_row and total_teams:
        if record_row["rank"] > total_teams / 2:
            items.append((False, "Standings still rough", esc(record_row["wins"]) + "-" + esc(record_row["losses"]) + " record, " + str(record_row["rank"]) + " of " + str(total_teams) + " in your conference."))
    if not items:
        items.append((False, "No urgent flags from the numbers", "Cash, schedule, and roster all look steady based on today's data."))
    alert_html = ""
    if items[0][0]:
        alert_html = '<div class="alert-card"><div class="eyebrow">' + esc(items[0][1]) + '</div><p><span class="tag tag-calc">Calculated</span>&nbsp; ' + items[0][2] + '</p></div>'
    rec_html = "".join('<div class="rec' + (' urgent' if urgent else '') + '"><div class="idx">' + str(i) + '</div><div><h3>' + esc(title) + '</h3><p><span class="tag tag-calc">Calculated</span> ' + body + '</p></div></div>' for i, (urgent, title, body) in enumerate(items, start=1))
    extras = _financial_changes_html(data) + _training_pops_html(data) + _power_rankings_html(data)
    return (alert_html + '<section class="block" style="margin-top:8px;"><div class="block-head">'
            '<h2>What I\'d look at next</h2><span class="auto-badge">Auto-updated daily</span></div>'
            '<div class="rec-list">' + rec_html + '</div>' + extras + '</section>')

def _financial_changes_html(data):
    """This week vs. last week's category-level revenue/expense movers, plus
    (once a prior snapshot exists to diff against) how the season-end
    projection has moved since yesterday's run. Per Tom: one-time capital
    categories (player/staff acquisitions, arena expansions) don't belong
    here - they're investments, tracked in full on the Investments tab -
    so they're excluded the same way the season projection's run rate
    already excludes them (see PROJECTION_EXCLUDED_CATEGORIES/KEYWORDS)."""
    weeks = data["economy"]["weeks"]
    this_week = next((w for w in weeks if w["label"] == "This week"), None)
    last_week = next((w for w in weeks if w["label"] == "Last week"), None)
    if not this_week or not last_week:
        return ""
    cats = set(this_week["totals"]) | set(last_week["totals"])
    deltas = []
    for cat in cats:
        if cat in PROJECTION_EXCLUDED_CATEGORIES:
            continue
        label = humanize(cat)
        if any(kw in label for kw in PROJECTION_EXCLUDED_KEYWORDS):
            continue
        try:
            cur = float(this_week["totals"].get(cat, 0.0))
            prev = float(last_week["totals"].get(cat, 0.0))
        except (TypeError, ValueError):
            continue
        delta = cur - prev
        if abs(delta) < 1:
            continue
        deltas.append((cat, prev, cur, delta))
    deltas.sort(key=lambda d: -abs(d[3]))
    top = deltas[:6]
    if not top:
        rows_html = '<tr><td colspan="3" class="sub">no significant week-over-week category changes</td></tr>'
    else:
        rows_html = "".join(
            f'<tr><td>{esc(humanize(cat))}</td>'
            f'<td class="num">{money_html(prev)} &rarr; {money_html(cur)}</td>'
            f'<td class="num {"credit" if delta >= 0 else "debit"}">{"+" if delta >= 0 else "-"}{money_html(abs(delta)).lstrip("$")}</td></tr>'
            for cat, prev, cur, delta in top
        )
    html_out = (
        '<div class="eyebrow" style="margin:14px 0 6px;">Financial changes &middot; this week vs. last week</div>'
        '<div class="tbl-scroll"><table style="min-width:0;"><thead><tr><th class="sortable" data-col="0">Category</th>'
        '<th class="num sortable" data-col="1">Last &rarr; This week</th><th class="num sortable" data-col="2">Change</th></tr></thead>'
        f'<tbody>{rows_html}</tbody></table></div>'
    )
    proj = data.get("projection") or {}
    change = proj.get("change_vs_prev")
    if change is not None:
        change_color = "var(--positive)" if change >= 0 else "var(--negative)"
        html_out += (
            '<p class="block-note" style="margin-top:8px;">Season-end projection: '
            f'<b style="color:{change_color};">{"+$" if change >= 0 else "-$"}{abs(change):,.0f}</b> vs. yesterday\'s '
            f'snapshot (now {money_html(proj.get("projected_primary"))}).</p>'
        )
    return html_out

def _training_pops_html(data):
    """This training week's pops and drops (since the most recent Friday
    reset - the game's own live signal, see update_skill_pop_tracking) and
    a season-to-date per-skill breakdown per training-cohort player."""
    pops = data.get("training_pops") or {}
    players = pops.get("players") or []
    week_start = pops.get("week_start")
    season_start = pops.get("season_start")

    def skill_list(by_skill):
        return ", ".join(
            f'<span style="color:var({"--positive" if amt >= 0 else "--negative"});">'
            f'{esc(skill)} {"+" if amt >= 0 else ""}{amt:g}</span>'
            for skill, amt in sorted(by_skill.items(), key=lambda kv: -kv[1])
        )

    # Per Tom (2026-11-25): only players marked "Trainee" on the Roster tab.
    # Every tracked player is rendered with data-playerid so the page can
    # re-filter instantly when a role changes (ssbbApplyTrainingPops, same
    # trainee set as the Training Strategy cards); players who aren't
    # trainees in this run's config start hidden.
    def hidden(p):
        return "" if p["playerid"] in TRAINING_COHORT_IDS else ' style="display:none;"'

    def week_summary(p):
        bits = []
        if p["this_week_pops"]:
            bits.append(f'<span style="color:var(--positive);">{p["this_week_pops"]} '
                        f'pop{"" if p["this_week_pops"] == 1 else "s"}</span>')
        if p["this_week_drops"]:
            bits.append(f'<span style="color:var(--negative);">{p["this_week_drops"]} '
                        f'drop{"" if p["this_week_drops"] == 1 else "s"}</span>')
        return " and ".join(bits)

    this_week = [p for p in players if p["this_week_pops"] or p["this_week_drops"]]
    week_any = any(p["playerid"] in TRAINING_COHORT_IDS for p in this_week)
    items = "".join(
        f'<li class="js-pop-item" data-playerid="{esc(p["playerid"])}"{hidden(p)}>{esc(p["name"])}: '
        f'<b>{week_summary(p)}</b> &mdash; {skill_list(p["this_week_by_skill"])}</li>'
        for p in this_week
    )
    recent_block = (
        f'<div class="js-pops-group"{"" if week_any else ' style="display:none;"'}>'
        f'<p style="margin:0 0 6px;"><b>This training week</b> (since the {esc(week_start)} Friday reset):</p>'
        f'<ul style="margin:0 0 10px; padding-left:18px;">{items}</ul></div>'
        f'<p class="block-note js-pops-empty" style="margin:0 0 10px;{"display:none;" if week_any else ""}">'
        f'No pops or drops for trainees yet this training week (since {esc(week_start)}).</p>'
    )

    season_players = [p for p in players if p["season_pops"] or p["season_drops"]]
    season_any = any(p["playerid"] in TRAINING_COHORT_IDS for p in season_players)
    rows = "".join(
        f'<tr class="js-pop-item" data-playerid="{esc(p["playerid"])}"{hidden(p)}><td>{esc(p["name"])}</td>'
        f'<td class="num" style="color:var(--positive);">{p["season_pops"]}</td>'
        f'<td class="num" style="color:var(--negative);">{p["season_drops"]}</td>'
        f'<td>{skill_list(p["season_by_skill"])}</td></tr>'
        for p in season_players
    )
    since = f' (started Monday {esc(season_start)})' if season_start else ""
    totals_block = (
        f'<div class="js-pops-group"{"" if season_any else ' style="display:none;"'}>'
        f'<p style="margin:0 0 6px;"><b>This season</b>{since}:</p>'
        '<div class="tbl-scroll"><table style="min-width:0;"><thead><tr><th class="sortable" data-col="0">Trainee</th>'
        '<th class="num sortable" data-col="1">Pops</th><th class="num sortable" data-col="2">Drops</th>'
        '<th class="sortable" data-col="3">By skill (season)</th></tr></thead>'
        f'<tbody>{rows}</tbody></table></div></div>'
        f'<p class="block-note js-pops-empty" style="margin:0;{"display:none;" if season_any else ""}">'
        f'No pops or drops for trainees yet this season{since}.</p>'
    )
    tip = info_tip(
        '<span class="tag tag-rec">[Inference]</span> '
        'Pops and drops come directly from roster.aspx\'s own live \'pop\' flag on each skill - a signed net change '
        'since the current training week\'s Friday reset - bucketed by which training week they landed in, not '
        'just "since the last daily check." Season totals count only this season\'s training weeks: the season starts on '
        'the Monday before our first league match in schedule.aspx, and a week counts if its Friday reset falls '
        'on or after that Monday. Weeks from earlier seasons are kept but not counted. Only players marked Trainee '
        'on the Roster tab are listed; a newly marked trainee\'s pops are tracked from the next daily run.'
    )
    return (
        f'<div class="js-training-pops"><div class="eyebrow" style="margin:14px 0 6px;">Training overview{tip}</div>'
        + recent_block + totals_block + '</div>'
    )

def _teams_to_watch_html(data):
    """Per Tom: a big hire should put a team on the radar immediately
    (time-sensitive, shown first), and rating outliers are top priority -
    so each category gets one card (icon + label) with the #1 team
    emphasized as the "value" and the next two teams as smaller-font
    runners-up in the card's "foot" (reusing the existing .stat-card
    layout, whose .foot is already styled smaller/muted than .value) -
    see compute_ratings_watchlist."""
    big_hires = data.get("big_hires") or []
    cards = (data.get("ratings_watchlist") or {}).get("cards") or []
    if not big_hires and not cards:
        return ""
    parts = ['<div class="eyebrow" style="margin:14px 0 6px;">Teams to watch</div>']
    if big_hires:
        items = "".join(
            f'<li><b>{esc(h["team_name"])}</b> signed <b>{esc(h["player_name"])}</b> '
            f'({money_html(h["salary"])}/wk vs. their own roster median of {money_html(h["roster_median_salary"])}/wk)</li>'
            for h in big_hires
        )
        hires_tip = info_tip(
            '<span class="tag tag-rec">[Inference]</span> '
            'No transfer/bidding data exists for other teams in the BuzzerBeater API - this is inferred from a '
            'newly-appeared, high-salary roster entry vs. that team\'s own previous roster. Could be a real '
            'marquee signing, a loan return, or a cleared draft pick - a lead worth checking, not a confirmed '
            'transfer.'
        )
        parts.append(
            f'<p style="margin:0 0 4px;"><b>New big hires</b>{hires_tip}</p>'
            f'<ul style="margin:0 0 10px; padding-left:18px;">{items}</ul>'
        )
    if cards:
        def you_tag(is_us):
            return ' <span class=sub>(you)</span>' if is_us else ''

        def card_html(c):
            leader = c["leader"]
            runner_lines = "".join(
                f'{i + 2}. {esc(r["team"])}{you_tag(r["is_us"])} {r["value"]:.1f}<br>'
                for i, r in enumerate(c["runners_up"])
            )
            weak = c.get("weak_outlier")
            weak_line = (
                f'<span style="color:var(--negative);">&#9888; weakest: {esc(weak["team"])}{you_tag(weak["is_us"])} '
                f'{weak["value"]:.1f} ({weak["z"]:+.1f}&sigma;)</span><br>' if weak else ''
            )
            you_line = ""
            if c.get("you_avg") is not None and not leader["is_us"]:
                gap = c["you_gap"]  # leader's value minus our average; positive = leader ahead of us
                gap_color = "var(--negative)" if gap > 0 else "var(--positive)"
                gap_desc = f'leader +{gap:.1f} ahead' if gap > 0 else f'you +{-gap:.1f} ahead'
                you_line = (f'<div style="font-size:14px; font-weight:700; color:var(--ink); margin:4px 0 2px;">'
                            f'You: {c["you_avg"]:.1f} <span style="color:{gap_color};">({gap_desc})</span></div>')
            return (
                '<div class="stat-card">'
                f'<div class="label">{RATING_ICONS.get(c["category"], "")} {esc(c["label"])}</div>'
                f'<div class="value" style="font-size:18px;">{"&#9889; " if leader["is_outlier"] else ""}'
                f'{esc(leader["team"])}{you_tag(leader["is_us"])} &middot; {leader["value"]:.1f}</div>'
                f'{you_line}<div class="foot">{runner_lines}{weak_line}</div></div>'
            )
        cards_tip = info_tip(
            '<span class="tag tag-calc">Calculated</span> Outliers are ranked first: a team\'s category value more '
            'than 1.25 population standard deviations from the ranked pool\'s own mean in that category (a real '
            'standout strength or weakness, not just that team\'s own best stat), flagged with &#9889; on the '
            'leader or a red "weakest" callout. "You" is our own team\'s rating in that category, averaged over '
            'our own recent games, so the leader\'s number always has something of ours to compare against even '
            'on weeks we\'re not in the top-6 group ourselves. '
            '<span class="tag tag-rec">[Inference]</span> Player injuries aren\'t exposed anywhere in the '
            'BuzzerBeater API, so they\'re not reflected here.'
        )
        parts.append(
            f'<p style="margin:0 0 4px;"><b>Outlier &amp; top ratings</b>{cards_tip}</p>'
            '<div class="watch-cards">'
            + "".join(card_html(c) for c in cards) + '</div>'
        )
    return "".join(parts)

def _power_rankings_html(data):
    """Recent-form power rankings, built in fetch_division_power_rankings
    from real boxscore team ratings over each team's last few games -
    deliberately a different cut than the season-long standings table
    elsewhere on this page."""
    rankings = data.get("power_rankings") or []
    watch_html = _teams_to_watch_html(data)
    if not rankings:
        return (watch_html + '<div class="eyebrow" style="margin:14px 0 6px;">League power rankings &middot; recent form</div>'
                '<p class="block-note">Not available this run.</p>')

    # Per Tom: color each rating cell red if it's above our own average
    # (a category where an opponent outguns us) and green if it's below
    # (a category where we're already ahead). Like-for-like (per Tom,
    # 2026-10-15): each category cell is compared with OUR average in that
    # same category - the same per-category "You" value the outlier cards
    # above use - and only the composite "Avg" column is compared with our
    # overall composite.
    our_overall_avg = data.get("our_overall_avg")
    our_rating = data.get("our_rating") or {}

    def plain_cell(v):
        return f'{v:.1f}' if v is not None else '—'

    def cell(v, cat="composite"):
        if v is None:
            return '—'
        ref = our_overall_avg if cat == "composite" else our_rating.get(cat)
        if ref is None:
            return f'{v:.1f}'
        color = "var(--negative)" if v > ref else ("var(--positive)" if v < ref else "var(--ink)")
        return f'<span style="color:{color};">{v:.1f}</span>'

    def power_cell(v):
        return f'<b>{v:.1f}</b>' if v is not None else '—'

    next_opp_id = data.get("next_league_opponent_id")

    def row_html(r):
        is_next_opp = next_opp_id is not None and r["team_id"] == next_opp_id
        # Two different highlight colors so "us" and "next opponent" (two
        # separate, non-overlapping things - we can't play ourselves) each
        # read as their own signal rather than looking like the same badge.
        if r["is_us"]:
            row_style = ' style="background:var(--positive-soft);"'
        elif is_next_opp:
            row_style = ' style="background:var(--accent-soft);"'
        else:
            row_style = ''
        top_badge = ' <span class="tag tag-official" style="margin-left:4px;">Top 6</span>' if r.get("in_top_group") else ''
        next_badge = ' <span class="tag tag-calc" style="margin-left:4px;">Next opponent</span>' if is_next_opp else ''
        # Comparing our own row's rating cells against "our own average"
        # would just be circular, so it gets plain (uncolored) cells - the
        # red/green threat coloring only means something for an opponent.
        def rating_cell(v, cat="composite"):
            return plain_cell(v) if r["is_us"] else cell(v, cat)
        return (
            f'<tr class="{"us" if r["is_us"] else ""}"{row_style}>'
            f'<td>{r["power_rank"]}{"*" if r.get("used_fallback_diff") else ""}</td>'
            f'<td>{esc(r["name"])}{" <span class=sub>(you)</span>" if r["is_us"] else ""}{top_badge}{next_badge}</td>'
            f'<td class="num">{esc(r["recent_record"])}</td>'
            f'<td class="num">{rating_cell(r["outside_scoring"], "outside_scoring")}</td><td class="num">{rating_cell(r["inside_scoring"], "inside_scoring")}</td>'
            f'<td class="num">{rating_cell(r["outside_defense"], "outside_defense")}</td><td class="num">{rating_cell(r["inside_defense"], "inside_defense")}</td>'
            f'<td class="num">{rating_cell(r["rebounding"], "rebounding")}</td><td class="num">{rating_cell(r["offensive_flow"], "offensive_flow")}</td>'
            f'<td class="num"><b>{rating_cell(r.get("composite"))}</b></td>'
            f'<td class="num">{power_cell(r.get("power_score"))}</td></tr>'
        )

    rows_html = "".join(row_html(r) for r in rankings)

    def pct_cell(v):
        return f'{v * 100:.0f}%' if v is not None else '—'

    def component_cell(v):
        return f'{v:.1f}' if v is not None else '—'

    def criteria_row_html(r):
        row_style = ' class="us"' if r["is_us"] else ''
        hth = r.get("head_to_head_diff")
        hth_str = (f'{hth:+.1f}' if hth is not None else '—') + (' *' if r.get("used_fallback_diff") else '')
        return (
            f'<tr{row_style}>'
            f'<td>{r["power_rank"]}</td>'
            f'<td>{esc(r["name"])}{" <span class=sub>(you)</span>" if r["is_us"] else ""}</td>'
            f'<td class="num">{r.get("season_diff_rank") if r.get("season_diff_rank") is not None else "—"}</td>'
            f'<td class="num">{hth_str}</td>'
            f'<td class="num">{component_cell(r.get("composite"))}</td>'
            f'<td class="num">{component_cell(r.get("power_rating_component"))}</td>'
            f'<td class="num">{pct_cell(r.get("last5_win_pct"))}</td>'
            f'<td class="num">{component_cell(r.get("power_recent_component"))}</td>'
            f'<td class="num">{pct_cell(r.get("vs_top_win_pct"))}</td>'
            f'<td class="num">{component_cell(r.get("power_vs_top_component"))}</td>'
            f'<td class="num">{power_cell(r.get("power_score"))}</td></tr>'
        )

    criteria_rows_html = "".join(criteria_row_html(r) for r in rankings)
    criteria_tip = info_tip(
        '<span class="tag tag-calc">Calculated</span> Every number that feeds the Power score, unrounded. '
        '<b style="color:var(--ink)">Season rank</b> is naive season point-differential rank (padded by '
        'blowouts, not otherwise used). <b style="color:var(--ink)">H2H diff</b> is this team\'s average point '
        'differential against the current "Top 6" group only - the input to Top 6 selection, not the Power '
        'score; a <code>*</code> means it had no games yet against that group, so its selection weight shifted '
        'entirely onto its rating (see the League power rankings tooltip). <b style="color:var(--ink)">Rating</b> '
        'is the raw average boxscore composite (last up to 5 regular-season and playoff games); its component column is that '
        f'value min-max normalized 0-100 across the conference, weighted {POWER_WEIGHT_RATINGS * 100:.0f}% of '
        f'Power. <b style="color:var(--ink)">Last-5 / vs Top 6</b> are win% over those samples, weighted '
        f'{POWER_WEIGHT_RECENT_RECORD * 100:.0f}% and {POWER_WEIGHT_VS_TOP_RECORD * 100:.0f}% respectively - a '
        'missing component has its weight redistributed across whatever the team does have, so its column reads '
        '"—" rather than being silently scored 0.'
    )
    any_fallback = any(r.get("used_fallback_diff") for r in rankings)
    fallback_note = (' Rows marked * hadn\'t yet played anyone else in the top group when it was selected, so they '
                      'fell back to season-long point differential instead of a head-to-head number for that '
                      'selection step (doesn\'t affect the Power score itself).'
                      if any_fallback else '')
    next_opp_note = (' Your next scheduled league opponent is highlighted and badged even when they\'re outside '
                      'the top 6.' if next_opp_id and any(r["team_id"] == next_opp_id for r in rankings) else '')
    rankings_tip = info_tip(
        '<span class="tag tag-calc">Calculated</span> '
        'Every team in your conference gets a Power score (0-100), blending three weighted components: '
        f'<b style="color:var(--ink)">{POWER_WEIGHT_RATINGS * 100:.0f}%</b> overall rating (this run\'s boxscore '
        'ratings, min-max normalized against the whole conference), '
        f'<b style="color:var(--ink)">{POWER_WEIGHT_RECENT_RECORD * 100:.0f}%</b> win% over the last 5 competitive '
        f'games, <b style="color:var(--ink)">{POWER_WEIGHT_VS_TOP_RECORD * 100:.0f}%</b> win% specifically against '
        'the "Top 6" group (itself selected by head-to-head point differential among top teams, not season-wide '
        'diff, which a top team can pad by blowing out bottom-feeders - candidates for that selection are capped to '
        'the top half-plus of the conference by season diff, so a team that was never really in contention can\'t '
        'sneak into "Top 6" on one noisy game). A team missing a component (most often "vs Top 6" - it hasn\'t '
        'played all of them yet) has that weight redistributed across whatever components it does have, rather than '
        'being scored 0% on a record it hasn\'t had the chance to build.' + fallback_note + next_opp_note + ' '
        'Ratings themselves average each team\'s last up to 5 regular-season and playoff games (TV-flagged league '
        'games included; private league, cup, B3, friendlies and BBM excluded) - a different cut than the season-long '
        'standings shown elsewhere on '
        'this page. <b style="color:var(--ink)">Avg</b> is that team\'s 6 rating categories averaged into one '
        'number - the same composite the Power score\'s rating component is normalized from (see Criteria & '
        'scores). Each rating cell (not the Power score) is colored against YOUR average in that same category '
        '(the "Avg" column against your overall average, '
        f'{f"{our_overall_avg:.1f}" if our_overall_avg is not None else "n/a"}) - '
        '<span style="color:var(--negative);">red</span> above it (they outgun you there), '
        '<span style="color:var(--positive);">green</span> below it (you\'re already ahead) - except on your own '
        'row, where that comparison would just be circular. '
        '<span class="tag tag-rec">[Inference]</span> Player injuries aren\'t exposed anywhere in the BuzzerBeater '
        'API, so they\'re not reflected here - check a team\'s roster page manually if that matters.'
    )
    return (
        watch_html +
        f'<div class="eyebrow" style="margin:14px 0 6px;">League power rankings{rankings_tip}</div>'
        '<div class="power-view">'
        '<input type="radio" name="power-view" id="power-view-ratings" class="power-view-radio" checked>'
        '<input type="radio" name="power-view" id="power-view-criteria" class="power-view-radio">'
        '<div class="power-view-tabs">'
        '<label for="power-view-ratings">Ratings</label>'
        '<label for="power-view-criteria">Criteria &amp; scores</label>'
        '</div>'
        '<div class="power-view-panel power-view-panel-ratings tbl-scroll"><table><thead><tr>'
        '<th class="sortable" data-col="0">#</th><th class="sortable" data-col="1">Team</th><th class="num sortable" data-col="2">Record</th>'
        '<th class="num sortable" data-col="3">Out. Scoring</th><th class="num sortable" data-col="4">In. Scoring</th><th class="num sortable" data-col="5">Out. Defense</th>'
        '<th class="num sortable" data-col="6">In. Defense</th><th class="num sortable" data-col="7">Rebounding</th><th class="num sortable" data-col="8">Flow</th>'
        '<th class="num sortable" data-col="9">Avg</th><th class="num sortable" data-col="10">Power</th></tr></thead><tbody>' + rows_html + '</tbody></table></div>'
        '<div class="power-view-panel power-view-panel-criteria tbl-scroll"><table><thead><tr>'
        '<th class="sortable" data-col="0">#</th><th class="sortable" data-col="1">Team</th>'
        '<th class="num sortable" data-col="2">Season rank</th><th class="num sortable" data-col="3">H2H diff</th><th class="num sortable" data-col="4">Rating</th>'
        '<th class="num sortable" data-col="5">Rating pts</th><th class="num sortable" data-col="6">Last-5</th><th class="num sortable" data-col="7">Last-5 pts</th>'
        '<th class="num sortable" data-col="8">vs Top 6</th><th class="num sortable" data-col="9">vs Top 6 pts</th>'
        f'<th class="num sortable" data-col="10">Power{criteria_tip}</th></tr></thead><tbody>' + criteria_rows_html + '</tbody></table></div>'
        '</div>'
    )

# Categories excluded from the season-end projection's run rate: one-time
# capital costs (per Tom) rather than steady-state weekly finances - a
# player/staff hiring bonus or an arena expansion shouldn't be treated as
# "this is what a typical week costs from here on." Matched by exact tag
# where known, plus a keyword catch-all for any hiring-bonus-style category
# whose exact tag hasn't been observed yet (only "transfer" and
# "arenaExpansion" have actually shown up in this team's ledger so far).
PROJECTION_EXCLUDED_CATEGORIES = {"transfer", "arenaExpansion"}
PROJECTION_EXCLUDED_KEYWORDS = ("bonus",)

def _recurring_net_change(week):
    """Sum of a week's category totals, excluding one-time capital
    categories - NOT the same as final-initial (which includes them); that
    real total is still shown elsewhere (e.g. the weekly breakdown cards)
    unfiltered. Returns None if the week has no usable totals at all."""
    if not week:
        return None
    total = 0.0
    seen_any = False
    for cat, amt in (week.get("totals") or {}).items():
        if cat in PROJECTION_EXCLUDED_CATEGORIES:
            continue
        label = humanize(cat)
        if any(kw in label for kw in PROJECTION_EXCLUDED_KEYWORDS):
            continue
        try:
            total += float(amt)
            seen_any = True
        except (TypeError, ValueError):
            continue
    return total if seen_any else None

def compute_season_projection(data):
    """Pure version of the season-end cash projection - split out from the
    HTML renderer so the numeric result can also be stashed on `data` itself
    (see extract_data) and diffed against tomorrow's run to show how the
    projection is moving day over day, not just its current value."""
    weeks = data["economy"]["weeks"]
    this_week = next((w for w in weeks if w["label"] == "This week"), None)
    last_week = next((w for w in weeks if w["label"] == "Last week"), None)
    if not this_week:
        return {"error": "no_economy_data"}
    try:
        current_cash = float(this_week["final"])
    except (TypeError, ValueError):
        return {"error": "no_current_cash"}
    this_week_net = _recurring_net_change(this_week)
    last_week_net = _recurring_net_change(last_week)
    if this_week_net is None:
        return {"error": "no_category_breakdown"}

    # Derived from the schedule's last currently-known match (see
    # extract_data) - falls back to a hand-maintained config value only if
    # the schedule didn't yield one (e.g. no matches returned at all).
    season = data.get("season") or {}
    weeks_left = season.get("weeks_remaining")
    from_schedule = weeks_left is not None
    if weeks_left is None:
        weeks_left = SEASON_WEEKS_REMAINING

    if not weeks_left or weeks_left <= 0:
        return {"error": "no_weeks_remaining"}

    projected_primary = current_cash + this_week_net * weeks_left
    avg_net = (this_week_net + last_week_net) / 2 if last_week_net is not None else None
    projected_avg = current_cash + avg_net * weeks_left if avg_net is not None else None
    return {
        "current_cash": current_cash, "weeks_left": weeks_left, "from_schedule": from_schedule,
        "last_match_date": season.get("last_match_date"),
        "this_week_net": this_week_net, "avg_net": avg_net,
        "projected_primary": projected_primary, "projected_avg": projected_avg,
    }

def auto_season_projection_html(data):
    proj = data.get("projection") or {}
    err = proj.get("error")
    if err == "no_economy_data":
        return '<p class="block-note">No economy data returned.</p>'
    if err == "no_current_cash":
        return '<p class="block-note">Current cash balance not available.</p>'
    if err == "no_category_breakdown":
        return '<p class="block-note">No usable category breakdown for this week yet.</p>'
    if err == "no_weeks_remaining":
        return (
            '<p class="block-note"><span class="tag tag-rec">Not available</span> '
            'Couldn\'t work out how many of the season\'s 13 Monday resets are left - the schedule returned no '
            'usable match date, and no fallback is set in this team\'s <code>config.json</code> '
            '(<code>season_weeks_remaining</code>). This section will project end-of-season cash once one of '
            'those is available.</p>'
        )

    current_cash, weeks_left = proj["current_cash"], proj["weeks_left"]
    this_week_net, avg_net = proj["this_week_net"], proj["avg_net"]
    projected_primary, projected_avg = proj["projected_primary"], proj["projected_avg"]
    source_note = (f'derived from the schedule - last currently-listed match {esc(proj.get("last_match_date"))}'
                    if proj.get("from_schedule")
                    else 'from this team\'s config.json (the schedule didn\'t yield a match date to derive it from)')
    primary_class = "pos" if projected_primary >= 0 else "neg"

    stat_row = (
        '<div class="stat-row" style="margin-top:4px;">'
        f'<div class="stat-card"><div class="label">Current cash</div><div class="value">{money_html(current_cash)}</div>'
        f'<div class="foot">as of {esc(data["now"])}</div></div>'
        f'<div class="stat-card"><div class="label">Weeks remaining</div><div class="value">{weeks_left}</div>'
        f'<div class="foot">of {SEASON_TOTAL_MONDAYS} Monday resets — {source_note}</div></div>'
        f'<div class="stat-card{" alert" if primary_class == "neg" else ""}"><div class="label">Projected season-end cash' + info_tip(
            '<span class="tag tag-calc">Calculated</span> '
            f'Projects forward at a flat weekly run rate across the {weeks_left} remaining Monday resets - this week\'s '
            'recurring net change is the primary estimate, the 2-week average shown alongside for context. '
            '<b style="color:var(--ink)">Excludes player/staff hiring bonuses (transfers) and arena expansion costs</b> '
            'from the run rate itself - those are one-time capital events, not representative of a typical week, and '
            'would otherwise badly skew the projection (they still show up in full in the weekly breakdown and ledger '
            'above, just not counted toward this rate). It still doesn\'t know about one-time events that haven\'t '
            'happened yet (a new transfer, another expansion, a scouting spend). Treat this as a rough steady-state '
            'extrapolation, not a guarantee. '
            '<span class="tag tag-rec">[Inference]</span> Weeks remaining reflects only matches already listed on the '
            'schedule as of this run - if the league adds more fixtures later (e.g. a deep cup or playoff run extending '
            'the season), this number will grow to match on the next refresh, and today\'s projection would have been '
            'undercounting how much season is actually left.'
        ) + '</div>'
        f'<div class="value {primary_class}">{money_html(projected_primary)}</div>'
        f'<div class="foot">at this week\'s recurring run rate ({money_html(this_week_net)}/wk)</div></div>'
    )
    if projected_avg is not None:
        avg_class = "pos" if projected_avg >= 0 else "neg"
        stat_row += (
            f'<div class="stat-card"><div class="label">…using the 2-week average instead</div>'
            f'<div class="value {avg_class}">{money_html(projected_avg)}</div>'
            f'<div class="foot">recurring run rate {money_html(avg_net)}/wk</div></div>'
        )
    change = proj.get("change_vs_prev")
    if change is not None:
        change_class = "pos" if change >= 0 else "neg"
        stat_row += (
            f'<div class="stat-card"><div class="label">Since yesterday</div>'
            f'<div class="value {change_class}">{"+$" if change >= 0 else "-$"}{abs(change):,.0f}</div>'
            f'<div class="foot">projection moved vs. the previous snapshot</div></div>'
        )
    stat_row += '</div>'
    return stat_row

def auto_finance_weekly_html(data):
    weeks = data["economy"]["weeks"]
    this_week = next((w for w in weeks if w["label"] == "This week"), None)
    last_week = next((w for w in weeks if w["label"] == "Last week"), None)
    if not (this_week or last_week): return '<p class="block-note">No economy data returned.</p>'
    cols = [finance_card_html(w) for w in ([this_week, last_week] if this_week and last_week else weeks)]
    return f'<div class="two-col">{"".join(cols)}</div>'

def auto_roster_changes_html(data):
    roster = data["roster"]
    if roster["baseline"]: note = "No previous roster cached — this is the baseline run."
    elif roster["added"] or roster["removed"]:
        parts = []
        if roster["added"]: parts.append(f'<p style="margin:0 0 6px;"><b>New on roster:</b> {esc(", ".join(roster["added"]))}</p>')
        if roster["removed"]: parts.append(f'<p style="margin:0;"><b>No longer on roster:</b> {esc(", ".join(roster["removed"]))}</p>')
        note = "".join(parts)
    else: note = "No roster changes since last run."
    return (f'<div class="card"><div class="eyebrow" style="margin-bottom:8px;">{roster["size"]} players on roster</div>'
            f'<div class="block-note" style="margin:0;">{note}</div></div>')

def auto_staff_html(data):
    staff = data["staff"]
    if not staff:
        return '<p class="block-note">No staff data returned.</p>'
    cards = ""
    for s in staff:
        level_cell = f'{esc(s["level_word"])}' if s["level_word"] else (esc(s["level"]) if s["level"] is not None else "—")
        specialty_row = ""
        if s["role"] == "Trainer":
            spec = "none" if s["specialty"] in (None, "0") else s["specialty"]
            specialty_row = f'<div class="row"><span>Specialty</span><b>{esc(spec)}</b></div>'
        cards += (
            f'<div class="staff-card"><div class="role">{esc(s["role"])}</div>'
            f'<div class="who">{esc(s["name"]) or "—"}</div>'
            f'<div class="row"><span>Skill</span><b>{level_cell}</b></div>'
            f'{specialty_row}'
            f'<div class="row"><span>Weekly cost</span><b>{money_html(s["salary"])}</b></div></div>'
        )
    return f'<div class="staff-grid">{cards}</div>'

def auto_minutes_vs_money_html(data):
    rows = data["minutes_vs_money"]
    if not rows:
        return '<p class="block-note">No minutes data returned.</p>'
    bars = ""
    max_minutes = max((r["minutes"] for r in rows), default=1) or 1
    for r in rows:
        pct = min(100, round(100 * r["minutes"] / max_minutes)) if max_minutes else 0
        fill_class = "full" if r["minutes"] >= 45 else ""
        bars += (
            f'<div class="bar-row"><span class="lbl">{esc(r["name"])} <span class="sub">{money_html(r["salary"])}/wk, #{r["salary_rank"]} salary</span></span>'
            f'<div class="bar-track"><div class="bar-fill {fill_class}" style="width:{pct}%"></div></div><span class="val">{r["minutes"]} min</span></div>'
        )
    return f'<div class="card">{bars}</div>'

def auto_arena_glance_html(data):
    snap = data.get("arena_live")
    if not snap:
        return '<p class="block-note">No arena data returned.</p>'
    total_seats = snap["total_seats"]
    prices = snap["prices"]
    price_str = " / ".join(f'${prices.get(tier, 0):,.0f}' for tier in ARENA_SEAT_TIERS)
    return (
        f'<p class="block-note">{total_seats:,}-seat arena today. Ticket prices ({price_str}, Bleachers/Lower Tier/Courtside/Luxury). '
        f'Full-house ceiling at these prices: <b style="color:var(--ink)">{money_html(snap["max_sellout"])}</b>.</p>'
    )

def auto_arena_price_bars_html(data):
    snap = data.get("arena_live")
    if not snap:
        return '<p class="block-note">No arena data returned.</p>'
    prices = snap["prices"]
    # Max caps are fixed game-rule ceilings per tier, not exposed by arena.aspx.
    max_caps = {"bleachers": 20, "lowerTier": 70, "courtside": 200, "luxury": 1600}
    labels = {"bleachers": "Bleachers", "lowerTier": "Lower Tier", "courtside": "Courtside", "luxury": "Luxury Boxes"}
    bars = ""
    for tier in ARENA_SEAT_TIERS:
        price, cap = prices.get(tier, 0), max_caps[tier]
        pct = min(100, round(100 * price / cap)) if cap else 0
        bars += (
            f'<div class="price-bar"><span class="lbl">{labels[tier]}</span><div class="price-track">'
            f'<div class="price-fill" style="width:{pct}%"></div></div>'
            f'<div class="price-range">${price:,.0f} <span style="color:var(--ink-faint)">/ max ${cap:,.0f}</span></div></div>'
        )
    return bars

def _player_report_id(pid):
    return f"player-report-{pid}"

def _player_reports_html(rows):
    """Per Tom: each player row in the investments table should link to a
    report of its own - acquisition cost and every individual salary
    payment recorded for that player (not just the summed total already
    shown in the main table). One collapsed <details> per player with a
    purchase on record, opened via the row's "Report" link (see the
    a.report-link click handler in index.html)."""
    blocks = []
    for r in rows:
        payments = sorted(r.get("payments") or [], key=lambda p: p["date"], reverse=True)
        pay_rows = "".join(
            f'<tr><td>{esc(p["date"])}</td><td class="num">{money_html(p["amount"])}</td></tr>' for p in payments
        ) or '<tr><td colspan="2" class="sub">no salary payments recorded yet</td></tr>'
        acquired_note = ' <span class="sub">(estimated)</span>' if r.get("acquisition") == "drafted" else ''
        blocks.append(
            f'<details class="note" style="margin-bottom:10px;" id="{_player_report_id(r["playerid"])}">'
            f'<summary>{esc(r["name"])} &middot; acquired {esc(local_date(r["date"]))}{acquired_note}</summary>'
            '<div class="block-note" style="margin:8px 0;">'
            f'Acquisition cost <b style="color:var(--ink)">{money_html(r["price"])}</b> &middot; '
            f'{len(payments)} salary payment{"" if len(payments) == 1 else "s"} totaling '
            f'<b style="color:var(--ink)">{money_html(r["salary_paid"])}</b> &middot; TCO '
            f'<b style="color:var(--ink)">{money_html(r["tco"])}</b></div>'
            '<div class="tbl-scroll" style="box-shadow:none;"><table style="min-width:0;">'
            '<thead><tr><th class="sortable" data-col="0">Payday</th><th class="num sortable" data-col="1">Salary paid</th></tr></thead>'
            f'<tbody>{pay_rows}</tbody></table></div>'
            '</details>'
        )
    if not blocks:
        return ""
    return (
        '<div class="card" style="margin-top:16px;">'
        '<div class="eyebrow" style="margin-bottom:10px;">Player acquisition reports</div>'
        + "".join(blocks) + '</div>'
    )

def _expansion_report_id(i):
    return f"expansion-report-{i}"

# Seat build prices from docs/game-manual.md (Arena section): "$200 per
# bleacher seat, $700 per lower-tier seat, $2,000 per courtside seat and
# $16,000 per luxury box, paid when you confirm".
ARENA_SEAT_BUILD_COST = {"bleachers": 200, "lowerTier": 700, "courtside": 2000, "luxury": 16000}

def _arena_seat_openings(regimes):
    """Every point where the tracked seat counts went up (price-only changes
    also open a regime, so regimes are NOT one per expansion). Each opening
    carries the build cost the added seats imply at manual prices."""
    openings = []
    for i in range(1, len(regimes)):
        prev, cur = regimes[i - 1]["snapshot"]["seats"], regimes[i]["snapshot"]["seats"]
        added = {t: cur.get(t, 0) - prev.get(t, 0) for t in cur}
        if any(n > 0 for n in added.values()):
            cost = sum(max(n, 0) * ARENA_SEAT_BUILD_COST.get(t, 0) for t, n in added.items())
            openings.append({"index": i, "start": regimes[i]["start"], "added": added, "cost": cost})
    return openings

def _pair_expansions_with_openings(capex_sorted, openings):
    """Manual (Arena): construction is not immediate ("a day for every 500
    seats you add, up to 30 days") and "you cannot start new work until the
    last job is finished". So each expansion pairs with the first unclaimed
    seat opening on/after its payment date, preferring the one whose
    implied build cost equals what was paid. None = still under construction
    (or opened before tracking began)."""
    claimed, pairs = set(), []
    for c in capex_sorted:
        cands = [o for o in openings if o["index"] not in claimed and o["start"][:10] >= c["date"][:10]]
        exact = [o for o in cands if abs(o["cost"] - abs(c["amount"])) < 1]
        pick = (exact or cands or [None])[0]
        if pick is not None:
            claimed.add(pick["index"])
        pairs.append(pick)
    return pairs

def _expansion_reports_html(capex_list, regimes):
    """Per Tom: each expansion row should link to a report of its own -
    the expansion's cost and every individual home game's gate revenue
    from the day its seats opened until the next expansion's seats opened
    (or now). Every capex entry gets a block, so every Report link in the
    capex table has a target."""
    if not capex_list:
        return ""
    capex_sorted = sorted(capex_list, key=lambda c: c["date"])
    openings = _arena_seat_openings(regimes)
    pairs = _pair_expansions_with_openings(capex_sorted, openings)
    open_starts = sorted(o["start"] for o in openings)
    blocks = []
    for i, (c, op) in enumerate(zip(capex_sorted, pairs)):
        head = (f'<details class="note" style="margin-bottom:10px;" id="{_expansion_report_id(i)}">'
                f'<summary>{esc(c["label"])} &middot; {esc(local_date(c["date"]))} &middot; {money_html(c["amount"])}</summary>')
        if op is None:
            blocks.append(head + '<div class="block-note" style="margin:8px 0;">No new seats have opened in the tracked '
                          'arena snapshots since this payment yet (construction takes a day per 500 seats, up to 30 days).'
                          '</div></details>')
            continue
        nxt = next((s for s in open_starts if s[:10] > op["start"][:10]), None)
        matches = [m for r in regimes for m in r["matches"]
                   if m["date"][:10] >= op["start"][:10] and (nxt is None or m["date"][:10] < nxt[:10])]
        matches.sort(key=lambda m: m["date"], reverse=True)
        total = sum(m["amount"] for m in matches)
        count = len(matches)
        match_rows = "".join(
            f'<tr><td>{esc(local_date(m["date"]))}</td><td class="num">{money_html(m["amount"])}</td></tr>' for m in matches
        ) or '<tr><td colspan="2" class="sub">no home games recorded since this expansion opened yet</td></tr>'
        added = ", ".join(f'+{n:,} {t}' for t, n in op["added"].items() if n > 0)
        window = f'{esc(local_date(op["start"]))} &rarr; {esc(local_date(nxt)) if nxt else "now"}'
        avg_note = f' &middot; avg {money_html(total / count)}/game' if count else ''
        blocks.append(
            head + '<div class="block-note" style="margin:8px 0;">'
            f'Seats opened {esc(local_date(op["start"]))} ({esc(added)}) &middot; '
            f'Window {window} &middot; {count} home game{"" if count == 1 else "s"} &middot; '
            f'total gate revenue <b style="color:var(--ink)">{money_html(total)}</b>{avg_note}</div>'
            '<div class="tbl-scroll" style="box-shadow:none;"><table style="min-width:0;">'
            '<thead><tr><th class="sortable" data-col="0">Home date</th><th class="num sortable" data-col="1">Gate revenue</th></tr></thead>'
            f'<tbody>{match_rows}</tbody></table></div>'
            '</details>'
        )
    return (
        '<div class="card" style="margin-top:16px;">'
        '<div class="eyebrow" style="margin-bottom:10px;">Expansion reports</div>'
        + "".join(blocks) + '</div>'
    )

def auto_investments_html(data):
    inv = data["investments"]
    rows = inv["rows"]
    total_capex = inv["total_capex"]
    total_invested = inv["total_buys"] + total_capex

    stat_row = (
        '<div class="stat-row" style="margin-top:12px;">'
        f'<div class="stat-card"><div class="label">Total capital deployed</div><div class="value">{money_html(-total_invested)}</div>'
        f'<div class="foot">tracked since {esc(min((local_date(r["date"]) for r in rows), default="—"))}</div></div>'
        f'<div class="stat-card"><div class="label">Player acquisitions</div><div class="value">{money_html(-inv["total_buys"])}</div>'
        f'<div class="foot">{inv["count"]} purchase{"s" if inv["count"] != 1 else ""} tracked</div></div>'
        f'<div class="stat-card"><div class="label">Facility &amp; capex spend</div><div class="value">{money_html(-total_capex)}</div>'
        f'<div class="foot">{len(inv["capex"])} item{"s" if len(inv["capex"]) != 1 else ""} tracked</div></div>'
        f'<div class="stat-card"><div class="label">Realized from sales</div><div class="value{" pos" if inv["total_sells"] else ""}">{money_html(inv["total_sells"]) if inv["total_sells"] else "$0"}</div>'
        f'<div class="foot">{"since tracking began" if inv["total_sells"] else "no sales recorded yet"}</div></div></div>'
    )

    if rows:
        body = ""
        for r in rows:
            if r["sale"]:
                gain = r["sale"]["amount"] - r["tco"]
                sale_cell = (f'{money_html(r["sale"]["amount"])} <span style="color:var({"--positive" if gain >= 0 else "--negative"})">'
                             f'({"+" if gain >= 0 else ""}{money_html(gain)} vs TCO)</span>')
                status = (f'<span class="tag" style="background:var({"--positive-soft" if gain >= 0 else "--negative-soft"}); '
                          f'color:var({"--positive" if gain >= 0 else "--negative"});">Sold {esc(local_date(r["sale"]["date"]))}</span>')
            elif r["on_roster"]:
                sale_cell = '<span class="sub">still held</span>'
                status = '<span class="tag tag-official" style="background:var(--positive-soft); color:var(--positive);">On roster</span>'
            else:
                sale_cell = '<span class="sub">still held</span>'
                status = '<span class="tag" style="background:var(--warning-soft); color:var(--warning);">Off roster (release/trade, no sale recorded)</span>'
            skill_cell = f'{r["skill_now"]:g}' if r["skill_now"] is not None else "—"
            tco_per_skill_cell = f'${r["tco_per_skill"]:,.0f}' if r["tco_per_skill"] else "—"
            acquired_cell = esc(local_date(r["date"]))
            if r.get("acquisition") == "drafted":
                acquired_cell += ' <span class="sub" title="Drafted/home-grown - BuzzerBeater has no official transfer record for these, so this date is the best available estimate (a manually-supplied date, or failing that the day this ledger first tracked them), not an official acquisition date.">(estimated)</span>'
            report_link = f' <a href="#{_player_report_id(r["playerid"])}" class="report-link">Report</a>'
            body += (
                f'<tr><td class="name-cell">{esc(r["name"])}{report_link}</td><td>{acquired_cell}</td>'
                f'<td class="num">{money_html(r["price"])}</td>'
                f'<td class="num">{money_html(r["salary_paid"])}</td>'
                f'<td class="num">{money_html(r["tco"])}</td>'
                f'<td class="num">{money_html(r["tco_per_week"])}</td>'
                f'<td class="num">{skill_cell}</td>'
                f'<td class="num">{tco_per_skill_cell}</td>'
                f'<td class="num">{sale_cell}</td><td>{status}</td></tr>'
            )
        table = (
            '<div class="tbl-scroll"><table><thead><tr><th class="sortable" data-col="0">Player</th><th class="sortable" data-col="1">Acquired</th><th class="num sortable" data-col="2">Price paid</th>'
            '<th class="num sortable" data-col="3">Salary paid since</th><th class="num sortable" data-col="4">TCO</th><th class="num sortable" data-col="5">TCO / week</th>'
            '<th class="num sortable" data-col="6">Skill total now (TSP proxy)</th>'
            '<th class="num sortable" data-col="7">TCO / skill pt</th><th class="num sortable" data-col="8">Sale price</th><th class="sortable" data-col="9">Status</th></tr></thead>'
            f'<tbody>{body}</tbody></table></div>'
        )
    else:
        table = '<p class="block-note">No player purchases captured in the ledger yet.</p>'

    # Report ids are assigned by date-ascending order (matching how
    # _expansion_reports_html numbers its blocks), independent of whatever order the table itself displays.
    capex_ascending = sorted(inv["capex"], key=lambda c: c["date"])
    capex_report_index = {id(c): i for i, c in enumerate(capex_ascending)}

    if inv["capex"]:
        capex_rows = "".join(
            f'<tr><td>{esc(local_date(c["date"]))}</td><td>{esc(c["label"])} '
            f'<a href="#{_expansion_report_id(capex_report_index[id(c)])}" class="report-link">Report</a></td>'
            f'<td class="num debit">{money_html(c["amount"])}</td></tr>'
            for c in sorted(inv["capex"], key=lambda c: c["date"], reverse=True)
        )
        capex_html = (
            f'<div class="card" style="margin-top:16px;"><div class="eyebrow" style="margin-bottom:10px;">Facility &amp; capex spend</div>'
            f'<div class="tbl-scroll" style="box-shadow:none;"><table style="min-width:0;">'
            f'<thead><tr><th class="sortable" data-col="0">Date</th><th class="sortable" data-col="1">Item</th>'
            f'<th class="num sortable" data-col="2">Amount</th></tr></thead><tbody>{capex_rows}</tbody></table></div></div>'
        )
    else:
        capex_html = ""

    regimes = data["investments"]["arena"].get("regimes", [])
    return (stat_row + '<div style="margin-top:16px;">' + table + '</div>' + capex_html
            + _player_reports_html(rows) + _expansion_reports_html(inv["capex"], regimes)
            + auto_arena_revenue_html(data))

def auto_arena_revenue_html(data):
    arena = data["investments"]["arena"]
    regimes, pre = arena["regimes"], arena["pre_tracking"]

    pre_html = ""
    if pre:
        pre_html = (
            '<div class="price-bar price-bar--lv">'
            f'<span class="lbl">Before automated tracking began <span class="sub">({len(pre)} home date{"s" if len(pre) != 1 else ""}, revenue only, capacity/prices at the time unknown)</span></span>'
            f'<span class="val mono">{money_html(arena["pre_tracking_avg"])}/date</span></div>'
        )

    regime_html = ""
    if regimes:
        rows = ""
        for r in regimes:
            snap = r["snapshot"]
            seats_str = f'{snap["total_seats"]:,} seats'
            window = f'{esc(local_date(r["start"]))} &rarr; {esc(local_date(r["end"])) if r["end"] else "now"}'
            avg_str = money_html(r["avg"]) if r["avg"] is not None else "<span class=\"sub\">no home dates yet</span>"
            delta_str = ""
            if r["delta_vs_prev"] is not None:
                d = r["delta_vs_prev"]
                delta_str = f' <span style="color:var({"--positive" if d >= 0 else "--negative"})">({"+" if d >= 0 else ""}{money_html(d)} vs prior capacity)</span>'
            rows += (
                f'<tr><td>{window}</td><td class="num">{seats_str}</td><td class="num">{r["count"]}</td>'
                f'<td class="num">{avg_str}{delta_str}</td><td class="num">{money_html(r["max_sellout"])}</td></tr>'
            )
        regime_html = (
            '<div class="tbl-scroll" style="margin-top:10px;"><table style="min-width:0;">'
            '<thead><tr><th class="sortable" data-col="0">Capacity window</th><th class="num sortable" data-col="1">Seats</th>'
            '<th class="num sortable" data-col="2">Home dates</th>'
            '<th class="num sortable" data-col="3">Avg. gate revenue</th><th class="num sortable" data-col="4">Full-house ceiling</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
        )
    else:
        regime_html = '<p class="block-note" style="margin-top:10px;">No arena capacity snapshot recorded yet.</p>'

    revenue_tip = info_tip(
        '<span class="tag tag-official">Official · economy.aspx + arena.aspx, live each run</span> '
        'Every home game\'s actual gate revenue, bucketed by which capacity/price regime was in effect that night. '
        'A new regime opens automatically the moment arena.aspx reports a change in seat counts or prices. '
        '<span class="tag tag-rec">[Inference]</span> Capacity regimes are detected from this ledger\'s own '
        'snapshots. "Full-house ceiling" is every seat at that regime\'s prices, sold out.'
    )
    return (
        '<div class="card" style="margin-top:16px;">'
        f'<div class="eyebrow" style="margin-bottom:10px;">Ticket revenue tracked since each expansion{revenue_tip}</div>'
        + pre_html + regime_html +
        '</div>'
    )

def auto_roster_skills_html(data):
    rs = data["roster_skills"]
    rows = rs["rows"]
    if not rows:
        return '<p class="block-note">No roster data returned.</p>'
    group_header_cells = "".join(
        f'<th colspan="{len(tags)}" class="group-header{" grp-start" if gi else ""}">{esc(group_name)}</th>'
        for gi, (group_name, tags) in enumerate(SKILL_GROUPS)
    )
    # Column indices for the sortable header click handler
    # (ssbbSortRosterTable) - fixed leading columns are 0-4, then one index
    # per individual skill column in SKILL_GROUPS order, then the two
    # trailing columns. Computed here rather than hardcoded so this stays
    # correct if SKILL_GROUPS is ever reshuffled again.
    skill_header_cells = ""
    skill_col = 6
    for gi, (_, tags) in enumerate(SKILL_GROUPS):
        for ti, (_, label) in enumerate(tags):
            grp_class = " grp-start" if (gi and ti == 0) else ""
            skill_header_cells += f'<th class="num sortable{grp_class}" data-col="{skill_col}">{esc(label)}</th>'
            skill_col += 1
    total_skill_cols = sum(len(tags) for _, tags in SKILL_GROUPS)
    minutes_col = 6 + total_skill_cols
    status_col = minutes_col + 1
    body = ""
    for r in sorted(rows, key=lambda r: r["name"]):
        cells = ""
        for gi, (_, tags) in enumerate(SKILL_GROUPS):
            for ti, (tag, _) in enumerate(tags):
                cell = r[tag]
                label = skill_number_only(cell["value"]) if cell["value"] is not None else "—"
                pop = f' <span style="color:var(--positive)">{esc(cell["pop"])}</span>' if cell.get("pop") else ""
                grp_class = " grp-start" if (gi and ti == 0) else ""
                cells += f'<td class="num{grp_class}">{label}{pop}</td>'
        # Train?/Minutes/Status are placeholders, deliberately left for the
        # page's own JS to fill in after load - see ssbbApplyTrainingColumns
        # in docs/sharpshooters/index.html. This table is otherwise plain
        # server-rendered HTML with no knowledge of which training combo is
        # currently selected (that's a client-only, interactive choice), so
        # data-playerid is what lets the JS find the right row without
        # re-deriving or duplicating any of the skill-rendering logic above.
        body += (f'<tr data-playerid="{esc(r["playerid"])}"><td class="name-cell">{esc(r["name"])}</td><td>{esc(r["position"])}</td>'
                 f'<td class="num">{esc(r["age"])}</td><td class="num">{potential_label(r["potential"])}</td>'
                 f'<td class="num">{trainee_score_html(r.get("trainee_score"))}</td>'
                 f'<td class="js-train-cell">—</td>{cells}'
                 f'<td class="num js-minutes-cell">—</td><td class="js-status-cell">—</td></tr>')
    table = (
        '<div class="tbl-scroll"><table id="roster-skills-table" class="freeze-first-col" style="min-width:1200px;">'
        '<thead>'
        '<tr><th rowspan="2" class="sortable" data-col="0">Player</th><th rowspan="2" class="sortable" data-col="1">Pos</th>'
        '<th rowspan="2" class="num sortable" data-col="2">Age</th><th rowspan="2" class="num sortable" data-col="3">Potential</th>'
        '<th rowspan="2" class="num sortable" data-col="4">Trainee Score' + info_tip(
            '<span class="tag tag-rec">[Inference]</span> Trainee Score - a house metric, not an official '
            'BuzzerBeater figure - measures how a player\'s current total skill points (sum of the 12 above) '
            'compares to an "ideal trainee" bar: 60+ TSP at age 18, climbing ~10/season after that (a 19yo should '
            'start their season where an 18yo finished), '
            f'capped at {TRAINEE_SCORE_CAP_TSP} TSP since real growth decelerates with age rather than climbing forever. '
            f'Adjusted for {TRAINEE_SCORE_POPS_SO_FAR} pops already banked this season (team config\'s '
            '<code>trainee_score_pops_so_far</code> - update that by hand as the season progresses). '
            f'100 = exactly on the bar; over 100 means ahead of it. Potential only matters below '
            f'{TRAINEE_SCORE_LOW_POTENTIAL_THRESHOLD} (halves the score) - a deliberately blunt stand-in until a '
            'proper TSP/potential ratio replaces it.'
        ) + '</th>'
        '<th rowspan="2" class="sortable" data-col="5">Role</th>'
        f'{group_header_cells}'
        f'<th rowspan="2" class="num sortable" data-col="{minutes_col}">Minutes / threshold</th>'
        f'<th rowspan="2" class="sortable" data-col="{status_col}">Status</th></tr>'
        f'<tr>{skill_header_cells}</tr>'
        '</thead>'
        f'<tbody>{body}</tbody></table></div>'
    )
    # The section's explanation lives in the heading's info tip in index.html.
    return table

# Option 3 from the roster-readability discussion: split into narrower,
# position-specific tables so each only shows the skills that matter for that
# group's training doctrine - shorter tables, no horizontal scroll.
POSITION_GROUPS = [
    ("Guards", ["PG", "SG"], [
        ("jumpShot", "Jump Shot"), ("range", "Jump Range"), ("outsideDef", "Outside Def."),
        ("handling", "Handling"), ("passing", "Passing"), ("insideShot", "Inside Shot"),
        ("rebound", "Rebounding"), ("stamina", "Stamina"), ("freeThrow", "Free Throw"),
    ]),
    ("Forwards / Centers", ["SF", "PF", "C"], [
        ("insideShot", "Inside Shot"), ("insideDef", "Inside Def."), ("rebound", "Rebounding"),
        ("block", "Shot Blocking"), ("passing", "Passing"), ("driving", "Driving"),
        ("jumpShot", "Jump Shot"), ("outsideDef", "Outside Def."), ("stamina", "Stamina"), ("freeThrow", "Free Throw"),
    ]),
]

def auto_roster_by_position_html(data):
    rs = data["roster_skills"]
    rows = rs["rows"]
    if not rows:
        return '<p class="block-note">No roster data returned.</p>'
    sections = []
    for group_name, positions, cols in POSITION_GROUPS:
        group_rows = sorted((r for r in rows if r["position"] in positions), key=lambda r: r["name"])
        header_cells = "".join(f'<th class="num sortable" data-col="{4 + i}">{esc(label)}</th>' for i, (_, label) in enumerate(cols))
        if group_rows:
            body = ""
            for r in group_rows:
                cells = ""
                for tag, _ in cols:
                    cell = r[tag]
                    label = skill_number_only(cell["value"]) if cell["value"] is not None else "—"
                    pop = f' <span style="color:var(--positive)">{esc(cell["pop"])}</span>' if cell.get("pop") else ""
                    cells += f'<td class="num">{label}{pop}</td>'
                body += (f'<tr><td class="name-cell">{esc(r["name"])}</td><td>{esc(r["position"])}</td>'
                         f'<td class="num">{esc(r["age"])}</td><td class="num">{potential_label(r["potential"])}</td>{cells}</tr>')
        else:
            body = f'<tr><td colspan="{4 + len(cols)}" class="sub">No players on roster at this position right now.</td></tr>'
        table = (
            '<div class="tbl-scroll"><table>'
            '<thead><tr><th class="sortable" data-col="0">Player</th><th class="sortable" data-col="1">Pos</th>'
            '<th class="num sortable" data-col="2">Age</th><th class="num sortable" data-col="3">Potential</th>'
            f'{header_cells}</tr></thead>'
            f'<tbody>{body}</tbody></table></div>'
        )
        sections.append(
            f'<div class="eyebrow" style="margin:{"0" if group_name == POSITION_GROUPS[0][0] else "20px"} 0 8px;">{esc(group_name)}</div>'
            + table
        )
    # The section's explanation lives in the heading's info tip in index.html.
    return "".join(sections)

CLEARS_CHECK_SVG = (
    '<svg viewBox="0 0 24 24" width="30" height="30" role="img" aria-label="Clears training minutes threshold">'
    '<circle cx="12" cy="12" r="12" fill="var(--positive)"/>'
    '<path d="M7 12.5l3 3 7-7" stroke="var(--surface)" stroke-width="2.2" fill="none" stroke-linecap="round" stroke-linejoin="round"/>'
    '</svg>'
)

def training_status_html():
    # Label and minutes/status are placeholders, filled in by the page's own
    # JS (ssbbApplyTrainingCards) from the training combo selected in the
    # report's calculator - the only place the training focus is set.
    return (
        '<div style="display:flex; flex-wrap:wrap; gap:6px 18px; align-items:center; font-size:13px; color:var(--ink-soft); '
        'padding:6px 0 10px; margin-top:2px; border-bottom:1px solid var(--line);">'
        '<span>Training: <b class="js-training-label" style="color:var(--ink)">&mdash;</b></span>'
        '<span class="js-training-minutes">&hellip;</span>'
        '</div>'
    )

def auto_training_cards_html(data):
    cards = data["training_cards"]
    out = []
    for c in cards:
        if not c.get("on_roster", True):
            continue
        left_tags = ["jumpShot", "outsideDef", "driving", "insideShot", "rebound", "stamina"]
        right_tags = ["range", "handling", "passing", "insideDef", "block", "freeThrow"]
        skill_labels = dict(SKILL_DISPLAY_COLUMNS)

        def skill_cell(tag):
            s = c["skills"].get(tag, {})
            label = skill_label(s.get("value")) if s.get("value") is not None else "—"
            pop = f' <span style="color:var(--positive)">{esc(s["pop"])}</span>' if s.get("pop") else ""
            return f'<div style="padding:3px 0;">{esc(skill_labels[tag])}: <b>{label}</b>{pop}</div>'

        skill_rows = "".join(skill_cell(lt) + skill_cell(rt) for lt, rt in zip(left_tags, right_tags))
        # Border color and the checkmark badge reflect "clears" for the combo
        # selected in the report's calculator, so both start neutral here and
        # ssbbApplyTrainingCards sets them. js-clears-badge always exists in the
        # DOM (hidden) so the JS only ever toggles it.
        # Hidden until ssbbApplyTrainingCards reveals the ones ticked on the
        # Roster tab, so unticked players never flash on load.
        card_style = "position:relative; display:none;"
        badge_style = "position:absolute; top:14px; right:14px; display:none;"
        out.append(
            f'<div class="card training-cohort-card" data-playerid="{esc(c["playerid"])}" style="{card_style}">'
            f'<div class="js-clears-badge" style="{badge_style}">{CLEARS_CHECK_SVG}</div>'
            f'<div class="who" style="font-size:17px; font-weight:700; padding-right:38px;">{esc(c["name"])} <span class="sub">&middot; {esc(c["position"])}</span></div>'
            + training_status_html() +
            f'<div class="sub" style="margin:8px 0 8px;">Owner: {esc(data["team"]["name"])}</div>'
            '<div style="display:grid; grid-template-columns:1fr 1fr; gap:2px 18px; font-size:13px; color:var(--ink-soft); margin-bottom:10px;">'
            f'<span>Weekly salary: <b style="color:var(--ink)">{money_html(c["salary"])}</b></span>'
            f'<span>Game Shape: <b style="color:var(--ink)">{skill_label(c["game_shape"])}</b></span>'
            f'<span>DMI: <b style="color:var(--ink)">{esc(c["dmi"])}</b></span>'
            f'<span>Experience: <b style="color:var(--ink)">{skill_label(c["experience"])}</b></span>'
            f'<span>Age: <b style="color:var(--ink)">{esc(c["age"])}</b></span>'
            f'<span>Potential: <b style="color:var(--ink)">{potential_label(c["potential"])}</b></span>'
            f'<span>Height: <b style="color:var(--ink)">{esc(height_str(c["height"]))}</b></span>'
            '<span></span>'
            '</div>'
            f'<div style="display:grid; grid-template-columns:1fr 1fr; gap:3px 16px; font-size:13px; padding-top:8px; border-top:1px solid var(--line);">{skill_rows}</div>'
            '</div>'
        )
    return ('<p class="block-note js-no-training-candidates" style="display:none;">No training candidates marked yet - '
            'tick the Train? box next to a player in the Roster tab\'s skill table.</p>'
            '<div class="training-cards">' + "".join(out) + '</div>')

# ---------------------------------------------------------------------------
# Weekly-ideas build (2026-12-02, Tom approved ideas 1-3): Game Shape watch,
# salary floor headroom, promotion race. Each one is computed from data the
# daily job already stores (snapshot history, economy ledger, standings) plus
# one new API read (each conference team's unplayed league games).
# ---------------------------------------------------------------------------

def _snapshot_history(conn, team_key, exclude_id=None, limit=200):
    """(fetched_at, data) for this team's stored snapshots, oldest first."""
    rows = conn.execute(
        "SELECT id, fetched_at, data_json FROM snapshots WHERE team_key = ? ORDER BY id DESC LIMIT ?",
        (team_key, limit)).fetchall()
    out = []
    for rid, fetched_at, dj in reversed(rows):
        if exclude_id is not None and rid == exclude_id:
            continue
        try:
            out.append((fetched_at, json.loads(dj)))
        except json.JSONDecodeError:
            continue
    return out

# --- 1. Game Shape watch ----------------------------------------------------
# Game Manual, Training: "Players who do not play much each week tend to lose
# focus and their Game Shape will be sloppy. Players who play too much in a
# week will get tired and their Game Shape will also be low-quality. These
# changes are gradual, and will build up over a few weeks' time." The manual
# gives no minute cutoffs, so this section shows trends and minutes side by
# side and never claims a "right" number of minutes.
GAME_SHAPE_WEEKS = 6
# Manual, Training: "BuzzerBeater Madness, pickup games, private leagues,
# BuzzerBeater's Best, the All-Star Game and national-team games do not"
# count toward training minutes; BBM "do not count toward training or Game
# Shape". Only the families seen in schedule.aspx so far are listed.
GAME_SHAPE_EXCLUDED_FAMILIES = {"bbm", "pl"}

def _training_week_start_for(dt_utc):
    days_since_friday = (dt_utc.weekday() - 4) % 7
    c = dt_utc.replace(hour=5, minute=0, second=0, microsecond=0) - timedelta(days=days_since_friday)
    if c > dt_utc:
        c -= timedelta(days=7)
    return c

def _snap_utc(fetched_at):
    """Snapshot fetched_at is Brasília wall time ("YYYY-MM-DD HH:MM")."""
    return datetime.strptime(fetched_at[:16], "%Y-%m-%d %H:%M").replace(tzinfo=BRASILIA_TZ).astimezone(timezone.utc)

def build_game_shape_watch(history, data):
    """Per on-roster player: Game Shape and total minutes for each of the
    last GAME_SHAPE_WEEKS training weeks (Friday resets). A week's shape is
    the value in the last snapshot taken in that week; its minutes are that
    snapshot's running position_minutes total (the week's full total for
    past weeks). Weeks before this season's first training update are
    flagged, since the manual says that update resets everyone's shape."""
    now_utc = _snap_utc(data["now"])
    this_week = _training_week_start_for(now_utc)
    weeks = [this_week - timedelta(days=7 * k) for k in range(GAME_SHAPE_WEEKS, -1, -1)]
    season_start = (data.get("training_pops") or {}).get("season_start")
    by_week, snap_time = {}, {}  # week_start -> data / time of the last snapshot in that week
    game_starts = set()
    for fetched_at, d in history + [(data["now"], data)]:
        try:
            t = _snap_utc(fetched_at)
        except ValueError:
            continue
        ws = _training_week_start_for(t)
        by_week[ws], snap_time[ws] = d, t
        for m in (d.get("schedule") or {}).get("recent", []) + (d.get("schedule") or {}).get("upcoming", []):
            if (m.get("type") or "").split(".")[0] in GAME_SHAPE_EXCLUDED_FAMILIES:
                continue
            dt = parse_bb_datetime(m.get("start", ""))
            if dt:
                game_starts.add(dt)
    complete = {}  # week_start (Brasília date) -> full minutes recorded by a later run
    for _, d in history + [(data["now"], data)]:
        lw = d.get("position_minutes_last_week")
        if lw and lw.get("minutes") is not None:
            complete[lw["week_start"]] = lw["minutes"]
    # A week's minutes are complete only if its last snapshot was taken after
    # its last game had finished (a game is over well within 3 hours).
    partial_weeks = set()
    for ws, t in snap_time.items():
        last_game = max((g for g in game_starts if ws <= g < ws + timedelta(days=7)), default=None)
        if last_game and t < last_game + timedelta(hours=3) and ws != this_week:
            partial_weeks.add(ws)
    roles = data.get("player_roles") or {}
    players = []
    for card in data.get("training_cards") or []:
        if not card.get("on_roster"):
            continue
        pid = card["playerid"]
        series = []
        for ws in weeks:
            d = by_week.get(ws)
            shape, minutes = None, None
            if d is not None:
                c = next((x for x in d.get("training_cards") or [] if x.get("playerid") == pid), None)
                if c is not None:
                    try: shape = int(c.get("game_shape"))
                    except (TypeError, ValueError): shape = None
                pm = (d.get("position_minutes") or {}).get(pid)
                minutes = round(sum(pm.values())) if pm else (0 if d.get("position_minutes") is not None else None)
            wkey = ws.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d")
            is_partial = ws in partial_weeks
            if wkey in complete:
                pm_full = complete[wkey].get(pid)
                minutes, is_partial = (round(sum(pm_full.values())) if pm_full else 0), False
            pre_season = bool(season_start and ws.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d") < season_start)
            series.append({"week": ws.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d"), "shape": shape,
                           "minutes": minutes, "pre_season": pre_season, "partial": is_partial})
        # Observed in the stored snapshots: shape changes land at the Friday
        # training update, so the shape seen during week W comes from the
        # minutes of week W-1. Pair each week with those minutes.
        for i in range(1, len(series)):
            series[i]["prev_minutes"] = series[i - 1]["minutes"]
            series[i]["prev_partial"] = series[i - 1]["partial"]
        minutes_so_far = series[-1]["minutes"]
        series = series[1:]
        in_season = [s["shape"] for s in series if s["shape"] is not None and not s["pre_season"]]
        trend = (in_season[-1] - in_season[0]) if len(in_season) >= 2 else None
        players.append({"playerid": pid, "name": card.get("name"), "age": card.get("age"),
                        "role": roles.get(pid), "series": series, "trend": trend,
                        "shape_now": series[-1]["shape"], "minutes_so_far": minutes_so_far})
    # Games in the current training week (the manual's three-game-week advice).
    games_this_week = []
    for m in (data.get("schedule") or {}).get("recent", []) + (data.get("schedule") or {}).get("upcoming", []):
        dt = parse_bb_datetime(m.get("start", ""))
        if (m.get("type") or "").split(".")[0] in GAME_SHAPE_EXCLUDED_FAMILIES:
            continue
        if dt and this_week <= dt < this_week + timedelta(days=7):
            games_this_week.append({"start": m.get("start"), "type": m.get("type"),
                                    "label": f'{m.get("away")} @ {m.get("home")}'})
    return {"weeks": [w.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d") for w in weeks[1:]],
            "season_start": season_start, "players": players, "games_this_week": games_this_week}

ROLE_ORDER = {"role": 0, "trainee": 1, "locker": 2, None: 3}
ROLE_LABEL = {"role": "Role player", "trainee": "Trainee", "locker": "Locker room", None: "No role"}

def auto_game_shape_html(data):
    gs = data.get("game_shape_watch")
    if not gs or not gs.get("players"):
        return '<p class="block-note">Game Shape history not available yet.</p>'
    weeks = gs["weeks"]
    head = ('<th class="num" title="Minutes played so far in the current training week">Min. this wk</th>'
            + "".join(f'<th class="num" style="white-space:nowrap">{"Now" if i == 0 else "Week of " + esc(w[5:])}</th>' for i, w in enumerate(reversed(weeks))))
    rows = ""
    for p in sorted(gs["players"], key=lambda p: (ROLE_ORDER.get(p["role"], 3), (p["trend"] if p["trend"] is not None else 0), p["name"] or "")):
        cells = ""
        for s in reversed(p["series"]):
            if s["shape"] is None:
                cells += '<td class="num sub">&ndash;</td>'
                continue
            style = ' style="opacity:.45"' if s["pre_season"] else ""
            mins = (f'<br><span class="sub">{"&ge;" if s.get("prev_partial") else ""}{s["prev_minutes"]}&prime;</span>'
                    if s.get("prev_minutes") is not None else "")
            color = SKILL_COLOR_SCALE.get(s["shape"])
            word = SKILL_WORD_SCALE.get(s["shape"], "")
            cells += (f'<td class="num"{style} title="{esc(word)} ({s["shape"]})"><b style="color:var({color})">{s["shape"]}</b>{mins}</td>')
        t = p["trend"]
        if t is None: trend = '<span class="sub">&ndash;</span>'
        elif t < 0: trend = f'<span style="color:var(--negative);font-weight:600">&darr; {t}</span>'
        elif t > 0: trend = f'<span style="color:var(--positive);font-weight:600">&uarr; +{t}</span>'
        else: trend = '<span class="sub">steady</span>'
        rows += (f'<tr><td class="name-cell">{esc(p["name"])} <span class="sub">{esc(ROLE_LABEL.get(p["role"], "No role"))}, {esc(p["age"])}</span></td>'
                 f'<td class="num" style="white-space:nowrap">{trend}</td>'
                 f'<td class="num">{p["minutes_so_far"] if p.get("minutes_so_far") is not None else "&ndash;"}</td>{cells}</tr>')
    n_games = len(gs.get("games_this_week") or [])
    warn = ""
    if n_games >= 3:
        warn = (f'<div class="alert-card" style="margin:0 0 14px;"><b>{n_games} games this training week.</b> '
                'The manual: "If you have three games in a week, you should consider rotating your players unless all three games are really important."</div>')
    return (warn + '<div class="tbl-scroll"><table><thead><tr><th>Player</th><th class="num" title="Shape now minus the first in-season week shown">Trend</th>' + head +
            '</tr></thead><tbody>' + rows + '</tbody></table></div>'
            f'<p class="block-note">{n_games} game{"s" if n_games != 1 else ""} in the current training week. Each column is the Game Shape during that week; the minutes under it were played the week before, which is what that shape reflects (in the stored snapshots shape changes at the Friday training update). &ge; = a lower bound, because that week\'s last snapshot came before its last game. Faded = before this season\'s first training update, which resets everyone\'s shape.</p>')

# --- 2. Salary floor headroom ------------------------------------------------
# Game Manual, Economy: "you also agree to pay a minimum total salary ... If
# your players earn less than this total, this minimum salary will be
# deducted anyway." Percentages of the league's TV money by division level.
SALARY_FLOOR_PCT = {1: 2.415, 2: 1.87, 3: 1.30, 4: 1.00, 5: 0.70, 6: 0.70}
SALARY_FLOOR_GRACE_WEEKS = 24  # "does not apply to a manager's first club for its first 24 weeks"
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8}

def division_level(league_name):
    head = (league_name or "").split(".")[0].strip().upper()
    return ROMAN.get(head)

def build_salary_floor(history, data, club_since=None):
    level = division_level((data.get("team") or {}).get("league"))
    pct = SALARY_FLOOR_PCT.get(level)
    # Weekly payments, deduped by payment date across every stored snapshot.
    weeks = {}
    for _, d in history + [(data["now"], data)]:
        for t in (d.get("economy") or {}).get("transactions") or []:
            if t.get("tag") in ("playerSalaries", "tvMoney"):
                day = (t.get("date") or "")[:10]
                if day:
                    weeks.setdefault(day, {})[t["tag"]] = t.get("amount")
    rows = []
    for day in sorted(weeks):
        w = weeks[day]
        tv, pay = w.get("tvMoney"), w.get("playerSalaries")
        if tv is None or pay is None:
            continue
        floor = round(pct * tv) if pct else None
        rows.append({"date": day, "tv_money": tv, "payroll": -pay, "floor": floor,
                     "gap": (floor + pay) if floor is not None else None})
    roster_payroll = sum(float(c.get("salary") or 0) for c in data.get("training_cards") or [] if c.get("on_roster"))
    latest_tv = rows[-1]["tv_money"] if rows else None
    floor_now = round(pct * latest_tv) if (pct and latest_tv) else None
    applies_from = None
    if club_since:
        try:
            applies_from = (datetime.strptime(club_since, "%Y-%m-%d") + timedelta(weeks=SALARY_FLOOR_GRACE_WEEKS)).strftime("%Y-%m-%d")
        except ValueError:
            applies_from = None
    return {"weeks_total": len(rows), "level": level, "league_div": ((data.get("team") or {}).get("league") or "").split(".")[0] or None, "pct": pct, "weeks": rows[-8:], "roster_payroll": roster_payroll,
            "latest_tv": latest_tv, "floor_now": floor_now,
            "headroom": (floor_now - roster_payroll) if floor_now is not None else None,
            "club_since": club_since, "applies_from": applies_from, "today": data["now"][:10]}

def auto_salary_floor_html(data):
    sf = data.get("salary_floor")
    if not sf or not sf.get("pct") or sf.get("floor_now") is None:
        return '<p class="block-note">Salary floor not available (no TV money in the ledger yet, or unknown division).</p>'
    head = sf["headroom"]
    applies = sf.get("applies_from")
    active = applies is None or sf["today"] >= applies
    stats = (
        '<div class="stat-row" style="margin:6px 0 16px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));">'
        f'<div class="stat-card"><span class="sub">TV money / week</span><b class="mono">{money_html(sf["latest_tv"])}</b></div>'
        f'<div class="stat-card"><span class="sub">Salary floor ({round(sf["pct"]*100, 1):g}% of TV, Div {esc(sf.get("league_div") or sf["level"])})</span><b class="mono">{money_html(sf["floor_now"])}</b></div>'
        f'<div class="stat-card"><span class="sub">Current roster payroll</span><b class="mono">{money_html(sf["roster_payroll"])}</b></div>'
        f'<div class="stat-card"><span class="sub">{"Room under the floor" if head >= 0 else "Above the floor by"}</span><b class="mono">{money_html(abs(head))}</b></div>'
        '</div>')
    if head > 0:
        verdict = (f'Payroll is <b>{money_html(head)}</b> a week below the floor. '
                   + ('While the floor applies, that much salary could be added at no extra weekly cost.' if active else
                      f'Once the floor applies (from about <b>{esc(applies)}</b>), that much salary could be added at no extra weekly cost.'))
    else:
        verdict = f'Payroll is {money_html(-head)} a week above the floor, so the floor costs nothing extra.'
    rows = "".join(
        f'<tr><td style="white-space:nowrap">{esc(w["date"])}</td><td class="num">{money_html(w["tv_money"])}</td><td class="num">{money_html(w["floor"])}</td>'
        f'<td class="num">{money_html(w["payroll"])}</td><td class="num {"debit" if (w["gap"] or 0) < 0 else ""}">{money_html(w["gap"])}</td></tr>'
        for w in reversed(sf["weeks"]))
    table = ('<div class="tbl-scroll" style="margin-top:12px;"><table style="min-width:0;"><thead><tr><th>Economy update</th><th class="num">TV money</th>'
             '<th class="num">Floor</th><th class="num">Salaries charged</th><th class="num">Payroll vs floor</th></tr></thead><tbody>' + rows + '</tbody></table></div>')
    evidence = ""
    last = sf["weeks"][-1] if sf["weeks"] else None
    if last and last["floor"] and last["payroll"] < last["floor"] and abs(last["payroll"] - sf["roster_payroll"]) < 1:
        evidence = (f' The latest salary charge ({esc(last["date"])}, {money_html(last["payroll"])}) equals the roster payroll, '
                    'not the floor, so the floor is not being charged yet.')
    return stats + f'<p class="block-note">{verdict}{evidence}</p>' + table

# --- 3. Promotion race --------------------------------------------------------
# Game Manual, Standings: 22 league games; "The four top-ranked teams in each
# conference will make it into the playoffs"; "The 8th seed in each
# conference is automatically demoted, and the 5th-ranked team ... competes
# with the 7th-ranked team from the other conference in a best-of-three
# relegation series. 6th teams from both conferences will face each other."
LEAGUE_GAMES = 22
PLAYOFF_SPOTS = 4

def _unplayed_league_matches(session, team_id):
    """A team's not-yet-played regular-season league games from its
    schedule.aspx (no score yet), with the opponent id."""
    try:
        sched = fetch(session, "schedule.aspx", {"teamid": team_id})
    except (BBApiError, requests.RequestException):
        return None
    out = []
    for m in sched.findall(".//match"):
        if not (m.get("type") or "").startswith("league.rs"):
            continue
        away, home = m.find("awayTeam"), m.find("homeTeam")
        if away is None or home is None or away.findtext("score") is not None or home.findtext("score") is not None:
            continue
        is_home = home.get("id") == team_id
        out.append({"start": m.get("start", ""), "opp_id": away.get("id") if is_home else home.get("id"), "is_home": is_home})
    return sorted(out, key=lambda r: r["start"])

def fetch_conference_remaining(session, data):
    return {r["id"]: _unplayed_league_matches(session, r["id"]) for r in data["standings"]["rows"] if r.get("id")}

def build_promotion_race(data):
    rows = [dict(r) for r in (data.get("standings") or {}).get("rows") or []]
    if not rows:
        return None
    id_by_name = {r["name"]: r["id"] for r in data.get("division_rows") or []}
    power = {r.get("team_id"): r.get("power_score") for r in data.get("power_rankings") or []}
    ours = data.get("our_rating") or {}
    if ours.get("team_id") and ours.get("power_score") is not None:
        power.setdefault(ours["team_id"], ours["power_score"])
    remaining = data.get("conference_remaining") or {}
    for r in rows:
        r["id"] = r.get("id") or id_by_name.get(r["name"])
        r["w"], r["l"] = int(r.get("wins") or 0), int(r.get("losses") or 0)
        r["gp"] = r["w"] + r["l"]
        r["left"] = max(0, LEAGUE_GAMES - r["gp"])
        r["max_w"] = r["w"] + r["left"]
    rows.sort(key=lambda r: r["rank"])
    fourth = rows[PLAYOFF_SPOTS - 1] if len(rows) >= PLAYOFF_SPOTS else None
    for r in rows:
        others = [o for o in rows if o is not r]
        r["gb"] = ((fourth["w"] - r["w"]) + (r["l"] - fourth["l"])) / 2 if fourth else None
        # Clinched: fewer than 4 other teams can even reach our current wins.
        r["clinched_playoffs"] = sum(1 for o in others if o["max_w"] >= r["w"]) < PLAYOFF_SPOTS
        # Out: at least 4 other teams already have more wins than we can reach.
        r["out_of_playoffs"] = sum(1 for o in others if o["w"] > r["max_w"]) >= PLAYOFF_SPOTS
        r["safe_from_last"] = any(o["max_w"] < r["w"] for o in others)
        zone = "playoffs" if r["rank"] <= PLAYOFF_SPOTS else ("auto_drop" if r["rank"] == len(rows) else "play_down")
        r["zone"] = zone
        rem = remaining.get(r["id"])
        if rem is None:
            r["sos"], r["sos_n"], r["rem_listed"] = None, 0, None
        else:
            scores = [power.get(m["opp_id"]) for m in rem]
            known = [s for s in scores if s is not None]
            r["sos"] = sum(known) / len(known) if known else None
            r["sos_n"], r["rem_listed"] = len(known), len(rem)
    return {"rows": rows, "has_schedule": bool(remaining)}

def _ordinal(n):
    return "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")

ZONE_LABEL = {"playoffs": "Playoffs", "play_down": "Play-down", "auto_drop": "Auto drop"}
ZONE_STYLE = {"playoffs": "var(--positive)", "play_down": "var(--warning)", "auto_drop": "var(--negative)"}

def auto_promotion_race_html(data):
    pr = data.get("promotion_race")
    if not pr:
        return '<p class="block-note">Standings not available this run.</p>'
    body = ""
    for r in pr["rows"]:
        status = []
        if r["clinched_playoffs"]: status.append('<span style="color:var(--positive);font-weight:600">Clinched top 4</span>')
        elif r["out_of_playoffs"]: status.append('<span style="color:var(--negative);font-weight:600">Out of top 4</span>')
        if r["zone"] == "auto_drop" and r["safe_from_last"]: pass
        gb = "&ndash;" if r["gb"] is None or r["gb"] <= 0 else f'{r["gb"]:g}'
        sos = (f'{r["sos"]:.0f} <span class="sub">({r["sos_n"]}/{r["rem_listed"]})</span>' if r.get("sos") is not None
               else '<span class="sub">after next daily run</span>' if not pr["has_schedule"] else '<span class="sub">&ndash;</span>')
        body += (f'<tr{_row_attr(r)}><td class="num">{r["rank"]}</td><td class="name-cell">{esc(r["name"])}{_you(r)}</td>'
                 f'<td class="num" style="white-space:nowrap">{r["w"]}-{r["l"]}</td>'
                 f'<td style="white-space:nowrap"><span style="color:{ZONE_STYLE[r["zone"]]};font-weight:600">{ZONE_LABEL[r["zone"]]}</span>'
                 f'{"<br>" + " ".join(status) if status else ""}</td>'
                 f'<td class="num">{gb}</td><td class="num">{r["left"]}</td><td class="num">{sos}</td>'
                 f'<td class="num">{r["diff"] if r["diff"] is not None else ""}</td></tr>')
    us = next((r for r in pr["rows"] if r.get("is_us")), None)
    summary = ""
    if us:
        n = len(pr["rows"])
        if us["rank"] <= PLAYOFF_SPOTS:
            fifth = pr["rows"][PLAYOFF_SPOTS] if n > PLAYOFF_SPOTS else None
            lead = ((us["w"] - fifth["w"]) + (fifth["l"] - us["l"])) / 2 if fifth else None
            pos = (f'We are {us["rank"]}{_ordinal(us["rank"])} at {us["w"]}-{us["l"]}, inside the playoff places'
                   + (f', {lead:g} game{"s" if lead != 1 else ""} ahead of 5th' if lead is not None and lead > 0 else ', level with 5th' if lead == 0 else '') + '.')
        else:
            pos = f'We are {us["rank"]}{_ordinal(us["rank"])} at {us["w"]}-{us["l"]}, {us["gb"]:g} game{"s" if us["gb"] != 1 else ""} behind 4th.'
        summary = (f'<p class="block-note" style="margin:0 0 10px;">{pos} {us["left"]} of {LEAGUE_GAMES} league games left. '
                   'The manual: &ldquo;Avoid spending Crunch Times in the final weeks&rdquo;, since playoff and relegation games offer only Playoff Normal and Playoff Crunch Time.</p>')
    return (summary + '<div class="tbl-scroll"><table><thead><tr><th class="num">#</th><th>Team</th><th class="num">W-L</th><th>Zone</th>'
            '<th class="num">GB 4th</th><th class="num">Games left</th><th class="num">Remaining opp. power</th><th class="num">Diff</th></tr></thead><tbody>'
            + body + '</tbody></table></div>')

def enrich_offline(conn, team_key, data, exclude_id=None, club_since=None):
    """Everything above that needs only stored data (no API) - used by the
    daily job and by local tests that rebuild fragments from report.db."""
    history = _snapshot_history(conn, team_key, exclude_id=exclude_id)
    data["game_shape_watch"] = build_game_shape_watch(history, data)
    data["salary_floor"] = build_salary_floor(history, data, club_since or CLUB_SINCE)
    data["promotion_race"] = build_promotion_race(data)
    return data

def build_fragments(data):
    """Same marker->generator mapping the original patch_template() used,
    but returns {marker_name: html} instead of substituting into a template
    string - the frontend does that substitution client-side against the
    static page it already has, using this dict fetched from the DB."""
    generators = {"META": auto_meta_html, "OVERVIEW_STATS": auto_overview_stats_html,
                  "RECOMMENDATIONS": auto_recommendations_html,
                  "INVESTMENTS": auto_investments_html,
                  "ROSTER_SKILLS": auto_roster_skills_html,
                  "ROSTER_BY_POSITION": auto_roster_by_position_html,
                  "TRAINING_CARDS": auto_training_cards_html,
                  "TRANSACTION_LEDGER": auto_transaction_ledger_html,
                  "FINANCE_WEEKLY": auto_finance_weekly_html,
                  "SEASON_PROJECTION": auto_season_projection_html,
                  "ROSTER_CHANGES": auto_roster_changes_html,
                  "STAFF": auto_staff_html, "MINUTES_VS_MONEY": auto_minutes_vs_money_html,
                  "ARENA_GLANCE": auto_arena_glance_html, "ARENA_PRICE_BARS": auto_arena_price_bars_html,
                  "LEAGUE_ARENAS": auto_league_arenas_html,
                  "NEXT_GAME": auto_next_game_html,
                  "LEAGUE_TOP_PLAYERS": auto_league_top_players_html,
                  "GAME_SHAPE": auto_game_shape_html, "SALARY_FLOOR": auto_salary_floor_html,
                  "PROMOTION_RACE": auto_promotion_race_html}
    return {name: generators[name](data) for name in AUTO_MARKERS}

def most_recent_training_week_start(now_utc):
    """The training-minutes week resets Friday, per Tom - a different cycle
    than the Monday economy week (economy.aspx's thisWeek/lastWeek)."""
    days_since_friday = (now_utc.weekday() - 4) % 7  # Mon=0 ... Fri=4
    candidate = now_utc.replace(hour=5, minute=0, second=1, microsecond=0) - timedelta(days=days_since_friday)
    if candidate > now_utc:
        candidate -= timedelta(days=7)
    return candidate

ALL_POSITIONS = ["PG", "SG", "SF", "PF", "C"]

NON_TRAINING_MATCH_TYPES = {"bbm"}

def fetch_weekly_position_minutes(session, schedule_root, our_team_id, week_start_dt=None):
    """Sum each player's minutes played, broken down by position, across this
    training-week's already-played matches, via boxscore.aspx per match.

    Per Tom (confirmed against the Game Manual): BBM matches (schedule.aspx
    match type "bbm") don't count toward training, unlike league games -
    excluded via NON_TRAINING_MATCH_TYPES rather than an allowlist, since
    cup/playoff minutes are still unconfirmed and shouldn't be silently
    excluded on a guess."""
    week_start_dt = week_start_dt or most_recent_training_week_start(datetime.now(timezone.utc))
    week_start = week_start_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    week_end = (week_start_dt + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    minutes = {}
    for m in schedule_root.findall(".//match"):
        start = m.get("start", "")
        if start < week_start or start >= week_end:
            continue
        if m.get("type") in NON_TRAINING_MATCH_TYPES:
            continue
        away, home = m.find("awayTeam"), m.find("homeTeam")
        away_score = away.findtext("score") if away is not None else None
        home_score = home.findtext("score") if home is not None else None
        if away_score is None or home_score is None:
            continue  # not played yet
        matchid = m.get("id")
        if not matchid:
            continue
        try:
            box = fetch(session, "boxscore.aspx", {"matchid": matchid})
        except (BBApiError, requests.RequestException):
            continue
        for team_el in (box.find(".//awayTeam"), box.find(".//homeTeam")):
            if team_el is None or team_el.get("id") != our_team_id:
                continue
            for p in team_el.findall(".//boxscore/player"):
                pid = p.get("id")
                mins_el = p.find("minutes")
                if pid is None or mins_el is None:
                    continue
                by_pos = minutes.setdefault(pid, {pos: 0.0 for pos in ALL_POSITIONS})
                for pos in ALL_POSITIONS:
                    by_pos[pos] += float(mins_el.findtext(pos) or 0)
    return minutes

def total_minutes(position_minutes, positions=ALL_POSITIONS):
    return sum(position_minutes.get(pos, 0) for pos in positions)

# Per Tom (2026-10-15): only regular-season and playoff matches count toward
# the power rankings' ratings and records - not private league (pl.*), cup,
# B3, friendlies or BBM. schedule.aspx match types are dotted, with the
# competition family first: "league.rs" (regular season), "league.rs.tv"
# (TV-flagged regular season) and the league playoff types all share the
# "league" family, which is the same test next_league_opponent_id uses
# ("regular season or playoff"). An allowlist on the family, so any new
# non-league type (pl.po, a new cup format, ...) stays out by default.
POWER_RANKING_MATCH_FAMILIES = {"league"}

def _counts_for_power_rankings(match_type):
    return (match_type or "").split(".")[0] in POWER_RANKING_MATCH_FAMILIES
RATING_TAGS = ["outsideScoring", "insideScoring", "outsideDefense", "insideDefense", "rebounding", "offensiveFlow"]

def _parse_boxscore_team_rating(box_root, team_id, match_type):
    away_el, home_el = box_root.find(".//awayTeam"), box_root.find(".//homeTeam")
    if away_el is not None and away_el.get("id") == team_id:
        team_el, opp_el, is_home = away_el, home_el, False
    elif home_el is not None and home_el.get("id") == team_id:
        team_el, opp_el, is_home = home_el, away_el, True
    else:
        return None
    ratings_el = team_el.find("ratings")
    if ratings_el is None:
        return None
    try: team_score = int(team_el.findtext("score"))
    except (TypeError, ValueError): team_score = None
    try: opp_score = int(opp_el.findtext("score")) if opp_el is not None else None
    except (TypeError, ValueError): opp_score = None
    ratings = {}
    for tag in RATING_TAGS:
        try: ratings[tag] = float(ratings_el.findtext(tag))
        except (TypeError, ValueError): ratings[tag] = None
    return {
        "team_name": team_name(team_el), "opponent_name": team_name(opp_el) if opp_el is not None else None,
        "match_type": match_type, "is_home": is_home, "team_score": team_score, "opp_score": opp_score,
        "outside_scoring": ratings["outsideScoring"], "inside_scoring": ratings["insideScoring"],
        "outside_defense": ratings["outsideDefense"], "inside_defense": ratings["insideDefense"],
        "rebounding": ratings["rebounding"], "offensive_flow": ratings["offensiveFlow"],
    }

def _fetch_finished_matches(session, team_id, counts=None):
    """A team's finished regular-season and playoff matches this
    season (see POWER_RANKING_MATCH_FAMILIES), each with the opponent's id and both scores - shared raw
    material for both the head-to-head point-diff ranking below and the
    recent-form boxscore ratings, from a single schedule.aspx call (it
    already carries final scores for played games; no boxscore needed for
    this part)."""
    try:
        sched = fetch(session, "schedule.aspx", {"teamid": team_id})
    except (BBApiError, requests.RequestException):
        return []
    out = []
    for m in sched.findall(".//match"):
        if not (counts or _counts_for_power_rankings)(m.get("type")):
            continue
        away, home = m.find("awayTeam"), m.find("homeTeam")
        if away is None or home is None:
            continue
        away_score, home_score = away.findtext("score"), home.findtext("score")
        if away_score is None or home_score is None:
            continue
        matchid = m.get("id")
        if not matchid:
            continue
        is_home = home.get("id") == team_id
        team_score, opp_score = (home_score, away_score) if is_home else (away_score, home_score)
        opp_id = away.get("id") if is_home else home.get("id")
        try:
            team_score, opp_score = int(team_score), int(opp_score)
        except (TypeError, ValueError):
            continue
        out.append({"start": m.get("start", ""), "matchid": matchid, "type": m.get("type"),
                     "opp_id": opp_id, "is_home": is_home, "team_score": team_score, "opp_score": opp_score})
    out.sort(key=lambda r: r["start"])
    return out

def compute_top_group_by_head_to_head(session, conn, division_rows, top_n=6, recent_n=5, max_iterations=5):
    """Per Tom: season point differential should only count games between
    top teams, not padding from blowouts against bottom-feeders. Bootstrapped
    iteratively, since "who's a top team" and "diff against top teams only"
    are circular: seed an initial group from naive season diff (already in
    division_rows), recompute each team's average point diff using only
    games against the CURRENT group's members, re-rank, and repeat until the
    group stops changing - conferences here are small, so this converges in
    a pass or two.

    Selection score per candidate: head-to-head point diff vs the current
    group (min-max normalized to 0-100 across the pool, same technique
    compute_power_scores uses) blended 50/50 with the team's own recent-
    form composite rating (also normalized 0-100 across the pool). Per
    Tom (2026-09-17, after "Why is Honda Fever in the top 6?" showed a
    team with a bad-but-real head-to-head number outranking clearly
    stronger teams that simply hadn't played the current group yet): a
    team with NO games yet against the current group should not be
    penalized against one that has a real-but-poor number - instead its
    full 50% head-to-head weight transfers to the rating component, so
    the comparison is "how good is this team overall" rather than
    "does this team happen to have a data point yet." A team missing
    BOTH signals (no games, no rated boxscores) sorts last.

    Eligible candidates are capped to the top `max(top_n * 2, 10)` teams by
    naive season diff, not the whole division - caught live (2026-09-17):
    without this cap, a team with a terrible overall record could still
    enter the "top 6" on the strength of one lucky/noisy game against a
    current group member (group_diff averages over however few games a
    team has actually played against that group, which can be just 1) -
    e.g. a team ranked 13th of 16 by season diff briefly displaced a much
    stronger team on a single head-to-head data point. Capping the pool
    keeps the iterative re-ranking doing its job (correcting for blowout-
    padded season diff among genuinely competitive teams) without letting
    it be fooled by small-sample noise from teams that were never in
    contention to begin with.

    Each team's full-season match list is fetched once and reused across
    every iteration and by the caller (no repeated API calls); ratings are
    read from the match_ratings cache (see _rate_team_recent_form) and only
    hit the API for games not already cached. Returns
    (ranked_team_dicts, schedules_by_team_id)."""
    all_teams = [r for r in division_rows if r.get("id")]
    naive_ranked = sorted(all_teams, key=lambda t: t.get("diff_rank") if t.get("diff_rank") is not None else 999)
    pool_size = min(len(naive_ranked), max(top_n * 2, 10))
    teams = naive_ranked[:pool_size]
    schedules = {t["id"]: _fetch_finished_matches(session, t["id"]) for t in teams}
    by_id = {t["id"]: t for t in teams}

    composites = {t["id"]: (_rate_team_recent_form(session, conn, t, schedules, recent_n) or {}).get("composite") for t in teams}
    comp_vals = [v for v in composites.values() if v is not None]
    comp_lo, comp_hi = (min(comp_vals), max(comp_vals)) if comp_vals else (0, 1)
    comp_span = (comp_hi - comp_lo) or 1

    def rating_score(team_id):
        v = composites.get(team_id)
        return 100 * (v - comp_lo) / comp_span if v is not None else None

    def group_diff(team_id, current_group):
        games = [m for m in schedules.get(team_id, []) if m["opp_id"] in current_group]
        if not games:
            return None
        return sum(m["team_score"] - m["opp_score"] for m in games) / len(games)

    def score_group(current_group):
        diffs = {t["id"]: group_diff(t["id"], current_group) for t in teams}
        diff_vals = [v for v in diffs.values() if v is not None]
        diff_lo, diff_hi = (min(diff_vals), max(diff_vals)) if diff_vals else (0, 1)
        diff_span = (diff_hi - diff_lo) or 1
        scored = {}
        for t in teams:
            tid = t["id"]
            d = diffs[tid]
            rscore = rating_score(tid)
            if d is not None:
                hscore = 100 * (d - diff_lo) / diff_span
                blended = 0.5 * hscore + 0.5 * rscore if rscore is not None else hscore
            elif rscore is not None:
                blended = rscore
            else:
                blended = -9999
            scored[tid] = (blended, d)
        return scored

    group = {t["id"] for t in teams[:top_n]}  # teams is already naive-diff-rank sorted, from the pool cap above
    for _ in range(max_iterations):
        keyed = score_group(group)
        new_group = {tid for tid, _ in sorted(keyed.items(), key=lambda kv: kv[1][0], reverse=True)[:top_n]}
        if new_group == group:
            break
        group = new_group

    final_scores = score_group(group)
    final_keyed = {tid: final_scores[tid] for tid in group}  # score_group scores the whole pool (needed to find each new group) - only the converged top_n belongs in the output
    ranked_ids = sorted(final_keyed, key=lambda tid: final_keyed[tid][0], reverse=True)
    out = []
    for tid in ranked_ids:
        _, d = final_keyed[tid]
        out.append({**by_id[tid], "head_to_head_diff": d, "used_fallback_diff": d is None})
    return out, schedules

BIG_HIRE_SALARY_MULTIPLIER = 2.0

def detect_big_hires(session, conn, division_rows, run_date):
    """Per Tom: a team making a big-money signing should show up on the
    radar immediately, even before it shows up in results. There's no
    transfer/bidding endpoint in the BuzzerBeater API for other teams'
    activity, so this is inferred indirectly - diffing each conference
    team's roster.aspx against what was last observed here, and flagging
    any newly-appeared player whose salary is at least
    BIG_HIRE_SALARY_MULTIPLIER times that team's own PRE-signing median
    salary (the previous snapshot's roster, not the post-signing one - using
    the post-signing roster would let a marquee hire dilute its own
    baseline). A team's first-ever observation only seeds the baseline -
    nothing to diff against yet - same as the own-team roster tracker."""
    events = []
    for team in division_rows:
        team_id = team.get("id")
        if not team_id:
            continue
        try:
            roster_root = fetch(session, "roster.aspx", {"teamid": team_id})
        except (BBApiError, requests.RequestException):
            continue
        current = {}
        for p in roster_root.findall(".//player"):
            pid = p.get("id")
            if not pid:
                continue
            try: salary = float(p.findtext("salary"))
            except (TypeError, ValueError): salary = None
            name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip()
            current[pid] = {"name": name, "salary": salary}
        previous = load_opponent_roster(conn, team_id)
        if previous is not None:
            baseline = sorted(v["salary"] for v in previous.values() if v.get("salary") is not None)
            if len(baseline) >= 3:
                mid = len(baseline) // 2
                median_salary = baseline[mid] if len(baseline) % 2 else (baseline[mid - 1] + baseline[mid]) / 2
                if median_salary > 0:
                    for pid, info in current.items():
                        if pid in previous or info["salary"] is None:
                            continue
                        if info["salary"] >= BIG_HIRE_SALARY_MULTIPLIER * median_salary:
                            events.append({"team_id": team_id, "team_name": team.get("name"),
                                           "player_name": info["name"], "salary": info["salary"],
                                           "roster_median_salary": median_salary, "date": run_date})
        save_opponent_roster(conn, team_id, current)
    conn.commit()
    return events

RATING_CATEGORY_KEYS = ("outside_scoring", "inside_scoring", "outside_defense", "inside_defense", "rebounding", "offensive_flow")
RATING_LABELS = {"outside_scoring": "Outside Scoring", "inside_scoring": "Inside Scoring",
                  "outside_defense": "Outside Defense", "inside_defense": "Inside Defense",
                  "rebounding": "Rebounding", "offensive_flow": "Offensive Flow"}
# Display order of the outlier cards on the Overview tab only (per Tom,
# 2026-10-15). RATING_CATEGORY_KEYS stays as-is so nothing else shifts.
OUTLIER_CARD_ORDER = ("inside_scoring", "inside_defense", "rebounding", "outside_scoring", "outside_defense", "offensive_flow")
OUTLIER_Z_THRESHOLD = 1.25

def compute_overall_avg(rating):
    """Our own overall composite: rating's 6 category values, averaged.
    Used only for the composite "Avg" column in the power rankings table.
    Every per-category comparison uses OUR value in that same category
    instead (per Tom, 2026-10-15) - on the outlier cards' "You" line and
    in that category's table column:
      - Outside Scoring: rating["outside_scoring"]
      - Inside Scoring:  rating["inside_scoring"]
      - Outside Defense: rating["outside_defense"]
      - Inside Defense:  rating["inside_defense"]
      - Rebounding:      rating["rebounding"]
      - Offensive Flow:  rating["offensive_flow"]
    `rating` comes from _rate_team_recent_form (via build_report). None if
    `rating` is None or has no usable category values."""
    vals = [rating[k] for k in RATING_CATEGORY_KEYS if rating and rating.get(k) is not None] if rating else []
    return sum(vals) / len(vals) if vals else None
RATING_ICONS = {"outside_scoring": "\U0001F3AF", "inside_scoring": "\U0001F3C0", "outside_defense": "\U0001F9F1",
                 "inside_defense": "\U0001F6E1", "rebounding": "\U0001F504", "offensive_flow": "\U0001F30A"}

def compute_ratings_watchlist(rankings, our_rating=None):
    """One card per rating category over the current power-rankings pool.
    Per Tom: outliers are top priority - each card's leader is flagged as a
    statistical outlier when its value is unusual relative to the *other
    ranked teams* in that same category (a z-score across the pool), not
    just that team's own strongest stat. Overall-high ratings are the
    secondary view: the #1 team is shown emphasized with the next two
    teams as runners-up. A team that's a severe NEGATIVE outlier in a
    category (notably worse than the pool, not just last-place) is called
    out too, separately from the leader/runners-up. `our_rating` - our own
    team's per-category average rating over our last few games (see
    _rate_team_recent_form), computed independently of whether we're even
    in this ranked pool (see build_report) - supplies each card's "You"
    value: OUR average in that SAME category, so the leader's number is
    compared like-for-like (per Tom, 2026-10-15), never against our overall
    composite."""
    cards = []
    for cat in OUTLIER_CARD_ORDER:
        vals = [(r, r[cat]) for r in rankings if r.get(cat) is not None]
        if not vals:
            continue
        mean = sum(v for _, v in vals) / len(vals)
        stdev = 0.0
        if len(vals) >= 2:
            variance = sum((v - mean) ** 2 for _, v in vals) / len(vals)
            stdev = variance ** 0.5

        def z_of(v):
            return (v - mean) / stdev if stdev > 0 else 0.0

        ranked = sorted(vals, key=lambda rv: -rv[1])
        leader_team, leader_val = ranked[0]
        runners_up = [{"team": r["name"], "is_us": r.get("is_us", False), "value": v}
                      for r, v in ranked[1:3]]
        weak_team, weak_val = ranked[-1]
        weak_z = z_of(weak_val)
        weak_outlier = (
            {"team": weak_team["name"], "is_us": weak_team.get("is_us", False), "value": weak_val, "z": weak_z}
            if weak_z <= -OUTLIER_Z_THRESHOLD and weak_team is not leader_team else None
        )
        our_cat_val = our_rating.get(cat) if our_rating else None
        cards.append({
            "category": cat, "label": RATING_LABELS[cat],
            "leader": {"team": leader_team["name"], "is_us": leader_team.get("is_us", False), "value": leader_val,
                       "is_outlier": z_of(leader_val) >= OUTLIER_Z_THRESHOLD},
            "runners_up": runners_up, "weak_outlier": weak_outlier,
            "you_avg": our_cat_val,
            "you_gap": (leader_val - our_cat_val) if our_cat_val is not None else None,
        })
    return {"cards": cards}

def _rate_team_recent_form(session, conn, team, schedules, recent_n=5):
    """Average boxscore ratings (+ W-L) over a team's finished games, from
    an already-fetched schedules dict (see compute_top_group_by_head_to_
    head). Shared by fetch_division_power_rankings (for the top-N group,
    always the last `recent_n` games) and by build_report to rate our OWN
    team even when we're not in that top-N group - "vs. your average" in
    the watchlist needs something to compare against regardless of where
    we sit in the standings. Always the last `recent_n` games, for every
    team including ours (per Tom, 2026-10-15). Returns None if no rated
    games are found."""
    team_id = team["id"]
    finished = schedules.get(team_id, [])
    recent_matches = finished[-recent_n:]
    cached = load_cached_match_ratings(conn, team_id, [m["matchid"] for m in recent_matches])
    rows = []
    for m in recent_matches:
        row = cached.get(m["matchid"])
        if row is None:
            try:
                box = fetch(session, "boxscore.aspx", {"matchid": m["matchid"]})
            except (BBApiError, requests.RequestException):
                continue
            parsed = _parse_boxscore_team_rating(box, team_id, m["type"])
            if parsed is None:
                continue
            row = {**parsed, "match_date": m["start"][:10]}
            save_match_rating(conn, m["matchid"], team_id, row)
        rows.append(row)
    if not rows:
        return None

    def avg(key):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return sum(vals) / len(vals) if vals else None

    cat_avgs = {tag: avg(tag) for tag in RATING_CATEGORY_KEYS}
    composite_vals = [v for v in cat_avgs.values() if v is not None]
    composite = sum(composite_vals) / len(composite_vals) if composite_vals else None
    wins = sum(1 for r in rows if r.get("team_score") is not None and r.get("opp_score") is not None and r["team_score"] > r["opp_score"])
    losses = sum(1 for r in rows if r.get("team_score") is not None and r.get("opp_score") is not None and r["team_score"] < r["opp_score"])
    last5_win_pct = wins / (wins + losses) if (wins + losses) else None
    return {
        "team_id": team_id, "name": team["name"], "is_us": team.get("is_us", False),
        "season_diff_rank": team.get("diff_rank"), "head_to_head_diff": team.get("head_to_head_diff"),
        "used_fallback_diff": team.get("used_fallback_diff"), "games_used": len(rows),
        "recent_record": f"{wins}-{losses}", "last5_win_pct": last5_win_pct,
        "composite": composite, **cat_avgs,
    }

def _win_pct_vs_group(team_id, schedules, group_ids):
    """Win% for `team_id` specifically in games against other members of
    `group_ids` (the final converged top-N group), from that team's full-
    season match list - the "record against top teams" component of the
    Power score. None if no such games exist yet."""
    games = [m for m in schedules.get(team_id, []) if m["opp_id"] in group_ids and m["opp_id"] != team_id]
    if not games:
        return None
    wins = sum(1 for m in games if m["team_score"] > m["opp_score"])
    losses = sum(1 for m in games if m["team_score"] < m["opp_score"])
    return wins / (wins + losses) if (wins + losses) else None

POWER_WEIGHT_RATINGS = 0.50
POWER_WEIGHT_RECENT_RECORD = 0.15
POWER_WEIGHT_VS_TOP_RECORD = 0.35

def compute_power_scores(rankings, composite_range=None):
    """Per Tom's explicit weights: the "Power" column blends 3 components
    into one 0-100 score - 50% overall rating (this ranked pool's own
    composite ratings, min-max normalized so the best-rated team here
    scores 100 and the worst scores 0 - composite isn't naturally
    0-100 bounded on its own), 15% last-5-games win%, 35% win%
    specifically against other teams in this same group. A team missing
    a component (most often "vs top teams" - a team can be in the group
    without having played every other member yet) has that weight
    redistributed proportionally across whatever components it DOES
    have, rather than being silently scored as 0% on a record it simply
    hasn't had the chance to build yet. `composite_range`, when given,
    overrides the (min, max) used for normalization - so a team scored
    separately from the main ranked pool (our own row, when we're not in
    the top-N group) can still be normalized against that same pool's
    range rather than trivially against itself."""
    if composite_range is not None:
        lo, hi = composite_range
    else:
        composites = [r["composite"] for r in rankings if r.get("composite") is not None]
        lo, hi = (min(composites), max(composites)) if composites else (0, 1)
    span = (hi - lo) or 1
    for r in rankings:
        components = []
        rating_component = recent_component = vs_top_component = None
        if r.get("composite") is not None:
            rating_component = 100 * (r["composite"] - lo) / span
            components.append((POWER_WEIGHT_RATINGS, rating_component))
        if r.get("last5_win_pct") is not None:
            recent_component = 100 * r["last5_win_pct"]
            components.append((POWER_WEIGHT_RECENT_RECORD, recent_component))
        if r.get("vs_top_win_pct") is not None:
            vs_top_component = 100 * r["vs_top_win_pct"]
            components.append((POWER_WEIGHT_VS_TOP_RECORD, vs_top_component))
        # Kept per-row (not just folded into the final blend) so the report's
        # "Criteria & scores" toggle can show each 0-100 component alongside
        # the raw numbers it was derived from - see _power_rankings_html.
        r["power_rating_component"] = rating_component
        r["power_recent_component"] = recent_component
        r["power_vs_top_component"] = vs_top_component
        total_w = sum(w for w, _ in components)
        r["power_score"] = (sum(w * v for w, v in components) / total_w) if total_w else None
    return rankings

def fetch_division_power_rankings(session, conn, division_rows, top_n=6, recent_n=5):
    """Recent-form Power score for every team in our division/conference,
    rated using each team's actual boxscore ratings (scoring/defense/
    rebounding/flow) over their last `recent_n` finished games - a
    recent-form signal, distinct from the season-long standings table
    shown elsewhere. Per Tom: score everyone, not just a top-6 cut - the
    "top group" from compute_top_group_by_head_to_head is still computed
    (capped-pool head-to-head selection, see that function) and used as
    the reference set for each team's "record against top teams"
    component and the in_top_group flag, but every team in the division
    gets a full Power score and a row in the table. Boxscores are fetched
    once per (matchid, team) and cached in match_ratings forever after (a
    finished game's ratings never change), so a team's history only grows
    by the handful of matches played since the last run, not re-fetched
    from scratch every day."""
    group, schedules = compute_top_group_by_head_to_head(session, conn, division_rows, top_n=top_n, recent_n=recent_n)
    group_ids = {t["id"] for t in group}
    group_by_id = {t["id"]: t for t in group}  # carries head_to_head_diff/used_fallback_diff
    all_teams = [r for r in division_rows if r.get("id")]
    for t in all_teams:
        if t["id"] not in schedules:
            schedules[t["id"]] = _fetch_finished_matches(session, t["id"])
    rankings = []
    for team in all_teams:
        # Use the enriched group entry (has head_to_head_diff/
        # used_fallback_diff attached) for group members, so those
        # selection-diagnostic fields survive into the final row instead
        # of silently reading as None for every team.
        team = group_by_id.get(team["id"], team)
        rated = _rate_team_recent_form(session, conn, team, schedules, recent_n)
        if rated is not None:
            rated["vs_top_win_pct"] = _win_pct_vs_group(team["id"], schedules, group_ids)
            rated["in_top_group"] = team["id"] in group_ids
            rankings.append(rated)
    compute_power_scores(rankings)
    rankings.sort(key=lambda r: (r["power_score"] if r["power_score"] is not None else -999), reverse=True)
    for i, r in enumerate(rankings, start=1):
        r["power_rank"] = i
    conn.commit()
    return rankings

LEAGUE_ARENA_RECENT_HOME_GAMES = 5
ARENA_TIER_LABELS = {"total": "Total", "bleachers": "Bleachers", "lowerTier": "Lower Tier", "courtside": "Courtside", "luxury": "Luxury Boxes"}
# Per Tom: a "Total" category alongside the four seat tiers - the whole
# arena treated as one tier, so it gets the same rank/price/crowd/driver
# treatment. Listed first because it's the default tab.
ARENA_BENCH_CATEGORIES = ["total"] + ARENA_SEAT_TIERS
# How far apart (in natural-log units) a team's price edge and crowd-size
# edge over the league median have to be before one is called the driver
# of its revenue rather than "Balanced" - 0.15 is roughly a 16% gap.
ARENA_DRIVER_MARGIN = 0.15

def _record_league_arena_price(conn, team_id, snap):
    conn.execute("INSERT OR REPLACE INTO league_arena_prices (team_id, date, seats_json, prices_json) VALUES (?, ?, ?, ?)",
                 (team_id, snap["date"], json.dumps(snap["seats"]), json.dumps(snap["prices"])))

def _arena_at_date(conn, team_id, date):
    """(seats, prices, exact) in force on `date` - the latest recorded
    snapshot on or before it. With none that old (a game played before this
    team was first tracked), falls back to the earliest snapshot we have and
    flags it exact=False so the page can say the revenue is estimated."""
    row = conn.execute("SELECT seats_json, prices_json FROM league_arena_prices WHERE team_id=? AND date<=? "
                       "ORDER BY date DESC LIMIT 1", (team_id, date)).fetchone()
    exact = row is not None
    if row is None:
        row = conn.execute("SELECT seats_json, prices_json FROM league_arena_prices WHERE team_id=? "
                           "ORDER BY date ASC LIMIT 1", (team_id,)).fetchone()
    if row is None:
        return None, None, False
    return json.loads(row[0]), json.loads(row[1]), exact

def _parse_attendance(box_root):
    att_el = box_root.find(".//attendance")
    if att_el is None:
        return None
    out = {}
    for tier in ARENA_SEAT_TIERS:
        try: out[tier] = int(att_el.findtext(tier))
        except (TypeError, ValueError): out[tier] = 0
    return out

def _home_game_attendance(session, conn, team_id, match):
    row = conn.execute("SELECT attendance_json FROM match_attendance WHERE matchid=?", (match["matchid"],)).fetchone()
    if row:
        return json.loads(row[0])
    try:
        box = fetch(session, "boxscore.aspx", {"matchid": match["matchid"]})
    except (BBApiError, requests.RequestException):
        return None
    att = _parse_attendance(box)
    if att is None:
        return None
    conn.execute("INSERT OR REPLACE INTO match_attendance (matchid, home_team_id, match_date, match_type, attendance_json) "
                 "VALUES (?, ?, ?, ?, ?)", (match["matchid"], team_id, match["start"][:10], match["type"], json.dumps(att)))
    return att

def _median(vals):
    vals = sorted(v for v in vals if v is not None)
    if not vals: return None
    mid = len(vals) // 2
    return vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2

def summarize_team_arena(team, snap, games):
    """Per-tier averages over a team's sampled home league games. `games` is
    a list of {"attendance", "seats", "prices", "exact"}, each valued at the
    seats/prices in force on that game's date. avg_price is the realized
    (attendance-weighted) ticket price, so it stays honest when a team
    changed prices mid-sample."""
    tiers = {}
    n = len(games)
    for tier in ARENA_SEAT_TIERS:
        att = [g["attendance"].get(tier, 0) for g in games]
        rev = [g["attendance"].get(tier, 0) * g["prices"].get(tier, 0) for g in games]
        fills = [g["attendance"].get(tier, 0) / g["seats"][tier] for g in games if g["seats"].get(tier)]
        tiers[tier] = {
            "seats": snap["seats"].get(tier, 0), "price": snap["prices"].get(tier, 0),
            "avg_att": sum(att) / n if n else None, "avg_rev": sum(rev) / n if n else None,
            "avg_price": (sum(rev) / sum(att)) if sum(att) else snap["prices"].get(tier, 0),
            "fill": (sum(fills) / len(fills)) if fills else None,
        }
    total_rev = sum(t["avg_rev"] for t in tiers.values()) if n else None
    game_fills = [sum(g["attendance"].values()) / sum(g["seats"].values()) for g in games if sum(g["seats"].values())]
    total_att = sum(t["avg_att"] for t in tiers.values()) if n else None
    total_seats = snap["total_seats"]
    # Whole-arena "tier": price now is the seat-weighted list price, and the
    # realized price is revenue per fan - both depend on the seat mix as
    # well as on pricing (a few luxury boxes lift it a lot).
    tiers["total"] = {
        "seats": total_seats,
        "price": (sum(snap["seats"].get(t, 0) * snap["prices"].get(t, 0) for t in ARENA_SEAT_TIERS) / total_seats) if total_seats else 0,
        "avg_att": total_att, "avg_rev": total_rev,
        "avg_price": (total_rev / total_att) if total_att else None,
        "fill": (sum(game_fills) / len(game_fills)) if game_fills else None,
    }
    return {"team_id": team["id"], "name": team["name"], "is_us": team.get("is_us", False),
            "wins": team.get("wins"), "losses": team.get("losses"),
            "total_seats": snap["total_seats"], "games": n,
            "estimated": any(not g["exact"] for g in games), "total_rev": total_rev,
            "fill": (sum(game_fills) / len(game_fills)) if game_fills else None, "tiers": tiers}

def classify_arena_drivers(teams):
    """Per tier: rank teams by revenue/game and split each team's revenue
    edge over the league median into a price part and a crowd-size part.
    Revenue = attendance x price, so ln(rev/median) is (to a close
    approximation) ln(price/median) + ln(attendance/median) - whichever
    term is bigger by ARENA_DRIVER_MARGIN is what's doing the work."""
    import math
    sampled = [t for t in teams if t["games"]]
    for tier in ARENA_BENCH_CATEGORIES:
        med_price = _median([t["tiers"][tier]["avg_price"] for t in sampled if t["tiers"][tier]["avg_att"]])
        med_att = _median([t["tiers"][tier]["avg_att"] for t in sampled])
        ranked = sorted(sampled, key=lambda t: -(t["tiers"][tier]["avg_rev"] or 0))
        for i, t in enumerate(ranked, start=1):
            tt = t["tiers"][tier]
            tt["rank"] = i
            p_idx = tt["avg_price"] / med_price if med_price and tt["avg_price"] else None
            v_idx = tt["avg_att"] / med_att if med_att and tt["avg_att"] else None
            tt["price_idx"], tt["size_idx"] = p_idx, v_idx
            if p_idx is None or v_idx is None:
                tt["driver"] = None
            else:
                lp, lv = math.log(p_idx), math.log(v_idx)
                tt["driver"] = "Price" if lp - lv > ARENA_DRIVER_MARGIN else "Size" if lv - lp > ARENA_DRIVER_MARGIN else "Balanced"
        for t in teams:
            if not t["games"]:
                t["tiers"][tier].update({"rank": None, "price_idx": None, "size_idx": None, "driver": None})
    for i, t in enumerate(sorted(sampled, key=lambda t: -(t["total_rev"] or 0)), start=1):
        t["total_rank"] = i
    for t in teams:
        t.setdefault("total_rank", None)
    return teams

def fetch_league_arena_benchmark(session, conn, team_key, our_team_id, division_rows, run_date,
                                 recent_n=LEAGUE_ARENA_RECENT_HOME_GAMES):
    """Per Tom: every league team's arena (arena.aspx?teamid=, seats and
    prices) plus real per-tier attendance from its last `recent_n` home
    league games (boxscore.aspx), so the Arena tab can show who earns the
    most from each seat category and whether that's price or size. League
    games only - cup/friendly/BBM crowds aren't comparable."""
    # Our own price history is already in the ledger (recorded on every
    # change since tracking began) - seed it so our past games are valued
    # at the prices actually in force, not just today's.
    for snap in load_investment_ledger(conn, team_key).get("arena_snapshots", []):
        conn.execute("INSERT OR IGNORE INTO league_arena_prices (team_id, date, seats_json, prices_json) VALUES (?, ?, ?, ?)",
                     (our_team_id, snap["date"], json.dumps(snap["seats"]), json.dumps(snap["prices"])))
    teams, last_teams = [], []
    for team in division_rows:
        if not team.get("id"):
            continue
        try:
            snap = arena_snapshot(fetch(session, "arena.aspx", {"teamid": team["id"]}), run_date)
        except (BBApiError, requests.RequestException):
            continue
        if not snap:
            continue
        _record_league_arena_price(conn, team["id"], snap)
        try:
            matches = _fetch_finished_matches(session, team["id"])
        except (BBApiError, requests.RequestException):
            matches = []
        home = [m for m in matches if m.get("is_home") and (m.get("type") or "").startswith("league")][-recent_n:]
        games = []
        for m in home:
            att = _home_game_attendance(session, conn, team["id"], m)
            seats, prices, exact = _arena_at_date(conn, team["id"], m["start"][:10])
            if att is None or seats is None:
                continue
            games.append({"attendance": att, "seats": seats, "prices": prices, "exact": exact, "date": local_date(m["start"])})
        teams.append(summarize_team_arena(team, snap, games))
        # Same team, just its most recent home league game - the page's
        # "Last home game" toggle (ranked and classified on its own).
        last = summarize_team_arena(team, snap, games[-1:])
        last["last_date"] = games[-1]["date"] if games else None
        last_teams.append(last)
    conn.commit()
    if not teams:
        return None
    return {"recent_n": recent_n, "teams": classify_arena_drivers(teams), "last_teams": classify_arena_drivers(last_teams)}

def _idx_html(v):
    if v is None: return '—'
    color = "var(--positive)" if v >= 1.15 else "var(--negative)" if v <= 0.87 else "var(--ink-soft)"
    return f'<span style="color:{color}">{v:.2f}×</span>'

def _driver_html(d):
    if d is None: return '—'
    cls = {"Price": "tag-calc", "Size": "tag-official", "Balanced": "tag-rec"}[d]
    return f'<span class="tag {cls}">{d}</span>'

def _pct_html(v):
    return f'{100 * v:.0f}%' if v is not None else '—'

def _you(t):
    return ' <span class=sub>(you)</span>' if t["is_us"] else ''

def _row_attr(t):
    return ' style="background:var(--positive-soft);"' if t["is_us"] else ''

def _league_arena_insight(teams, tier):
    """One-line answer per tier: who leads, and how (price or size), plus
    where we sit and the gap to the leader."""
    ranked = sorted((t for t in teams if t["games"]), key=lambda t: t["tiers"][tier]["rank"])
    if not ranked:
        return ''
    lead, lt = ranked[0], ranked[0]["tiers"][tier]
    how = {"Price": f'price-led: {lt["price_idx"]:.2f}× the league median ticket at {lt["size_idx"]:.2f}× the median crowd',
           "Size": f'size-led: {lt["size_idx"]:.2f}× the median crowd at {lt["price_idx"]:.2f}× the median ticket',
           "Balanced": f'balanced: {lt["price_idx"]:.2f}× median price and {lt["size_idx"]:.2f}× median crowd'}.get(lt["driver"], '')
    line = (f'<b style="color:var(--ink)">{esc(lead["name"])}</b>{_you(lead)} leads at {money_html(lt["avg_rev"])}/game '
            f'({lt["avg_att"]:,.0f} of {lt["seats"]:,} seats at ~{money_html(lt["avg_price"])}) &middot; {how}.')
    us = next((t for t in ranked if t["is_us"]), None)
    if us and us is not lead:
        ut = us["tiers"][tier]
        line += (f' You: {money_html(ut["avg_rev"])}/game, #{ut["rank"]} of {len(ranked)} '
                 f'({ut["price_idx"]:.2f}× median price, {ut["size_idx"]:.2f}× median crowd, {_pct_html(ut["fill"])} full) &middot; '
                 f'gap to the leader {money_html(lt["avg_rev"] - ut["avg_rev"])}/game.')
    return f'<p class="block-note" style="margin:0 0 10px;">{line}</p>'

def _la_overall_table(teams, last):
    """All-tiers gate table for one window (average or last home game)."""
    sampled = sorted((t for t in teams if t["games"]), key=lambda t: t["total_rank"])
    unsampled = [t for t in teams if not t["games"]]
    rows = ""
    for t in sampled:
        tier_cells = "".join(
            f'<td class="num">{money_html(t["tiers"][tier]["avg_rev"])} <span class="sub">#{t["tiers"][tier]["rank"]}</span></td>'
            for tier in ARENA_SEAT_TIERS)
        last_cell = esc(t.get("last_date") or "—") if last else t["games"]
        rows += (f'<tr{_row_attr(t)}><td class="num">{t["total_rank"]}</td><td>{esc(t["name"])}{_you(t)}'
                 f'{" <span class=sub>*</span>" if t["estimated"] else ""}</td>'
                 f'<td class="num">{t["wins"] or 0}-{t["losses"] or 0}</td>'
                 f'<td class="num"><b>{money_html(t["total_rev"])}</b></td>{tier_cells}'
                 f'<td class="num">{t["total_seats"]:,}</td><td class="num">{_pct_html(t.get("fill"))}</td>'
                 f'<td class="num">{last_cell}</td></tr>')
    for t in unsampled:
        rows += (f'<tr{_row_attr(t)}><td class="num">—</td><td>{esc(t["name"])}{_you(t)}</td><td class="num">{t["wins"] or 0}-{t["losses"] or 0}</td>'
                 f'<td class="num">—</td>' + '<td class="num">—</td>' * 4 +
                 f'<td class="num">{t["total_seats"]:,}</td><td class="num">—</td><td class="num">{"—" if last else 0}</td></tr>')
    tier_heads = "".join(f'<th class="num sortable" data-col="{4 + i}">{ARENA_TIER_LABELS[tier]}</th>' for i, tier in enumerate(ARENA_SEAT_TIERS))
    return (
        '<div class="tbl-scroll"><table><thead><tr>'
        '<th class="num sortable" data-col="0">#</th><th class="sortable" data-col="1">Team</th><th class="num sortable" data-col="2">W-L</th>'
        f'<th class="num sortable" data-col="3">{"Gate" if last else "Total/game"}</th>{tier_heads}'
        '<th class="num sortable" data-col="8">Seats</th><th class="num sortable" data-col="9">Fill (game day)</th>'
        f'<th class="num sortable" data-col="10">{"Date" if last else "Games"}</th>'
        f'</tr></thead><tbody>{rows}</tbody></table></div>'
    )

def _la_tier_table(teams, tier, last):
    sampled = [t for t in teams if t["games"]]
    trs = ""
    for t in sorted(sampled, key=lambda t: t["tiers"][tier]["rank"]):
        tt = t["tiers"][tier]
        trs += (f'<tr{_row_attr(t)}><td class="num">{tt["rank"]}</td><td>{esc(t["name"])}{_you(t)}</td>'
                f'<td class="num"><b>{money_html(tt["avg_rev"])}</b></td>'
                f'<td class="num">{tt["seats"]:,}</td><td class="num">{"~" if tier == "total" else ""}{money_html(tt["price"])}</td>'
                f'<td class="num">{tt["avg_att"]:,.0f}</td><td class="num">{_pct_html(tt["fill"])}</td>'
                f'<td class="num">{_idx_html(tt["price_idx"])}</td><td class="num">{_idx_html(tt["size_idx"])}</td>'
                f'<td>{_driver_html(tt["driver"])}</td></tr>')
    return (
        f'{_league_arena_insight(teams, tier)}'
        '<div class="tbl-scroll"><table><thead><tr>'
        '<th class="num sortable" data-col="0">#</th><th class="sortable" data-col="1">Team</th>'
        f'<th class="num sortable" data-col="2">{"Revenue" if last else "Revenue/game"}</th><th class="num sortable" data-col="3">Seats</th>'
        f'<th class="num sortable" data-col="4">Price now</th><th class="num sortable" data-col="5">{"Crowd" if last else "Avg crowd"}</th>'
        '<th class="num sortable" data-col="6">Fill (game day)</th><th class="num sortable" data-col="7">Price vs median</th>'
        '<th class="num sortable" data-col="8">Crowd vs median</th><th class="sortable" data-col="9">Driver</th>'
        f'</tr></thead><tbody>{trs}</tbody></table></div>'
    )

def auto_league_arenas_html(data):
    bench = data.get("league_arenas")
    if not bench or not bench.get("teams"):
        return '<p class="block-note">League arena data not available this run.</p>'
    # Per Tom: toggle between the recent-games average and each team's last
    # home game. Both windows are rendered; .la-w-avg/.la-w-last blocks are
    # shown/hidden by the window radios (CSS in index.html). The window and
    # tier radios are siblings of every block they control, so flipping the
    # window keeps whichever seat category is open.
    windows = [("avg", bench["teams"])]
    if bench.get("last_teams"):
        windows.append(("last", bench["last_teams"]))
    sampled_any = [t for t in bench["teams"] if t["games"]]
    cats = [c for c in ARENA_BENCH_CATEGORIES if all(c in t["tiers"] for t in sampled_any)]
    any_est = any(t["estimated"] for _, ts in windows for t in ts)

    def both(render):
        return "".join(f'<div class="la-w-{w}">{render(ts, w == "last")}</div>' for w, ts in windows)

    win_labels = {"avg": f'Average &middot; last {bench["recent_n"]} home games', "last": "Last home game"}
    win_radios = "".join(f'<input type="radio" name="la-window" id="la-w-{w}" class="la-radio"{" checked" if i == 0 else ""}>'
                         for i, (w, _) in enumerate(windows))
    win_labels_html = "".join(f'<label for="la-w-{w}">{win_labels[w]}</label>' for w, _ in windows)
    win_nav = f'<div class="la-nav la-wnav">{win_labels_html}</div>' if len(windows) > 1 else ''
    tier_radios = "".join(f'<input type="radio" name="la-tier" id="la-t-{tier}" class="la-radio"{" checked" if i == 0 else ""}>'
                          for i, tier in enumerate(cats))
    tier_nav = "".join(f'<label for="la-t-{tier}">{ARENA_TIER_LABELS[tier]}</label>' for tier in cats)
    panes = "".join(f'<div class="la-pane la-p-{tier}">{both(lambda ts, last, tier=tier: _la_tier_table(ts, tier, last))}</div>'
                    for tier in cats)
    body = (
        f'{win_radios}{tier_radios}{win_nav}'
        '<div class="eyebrow" style="margin:4px 0 8px;">Gate revenue per home league game &middot; all tiers</div>'
        f'<div class="la-overall">{both(_la_overall_table)}</div>'
        '<div class="eyebrow" style="margin:22px 0 8px;">By seat category &middot; who earns the most, and how</div>'
        f'<div class="la-nav">{tier_nav}</div><div class="la-panes">{panes}</div>'
    )
    foot = (f'<p class="block-note" style="margin-top:10px;">Average: each team\'s last {bench["recent_n"]} home league games; '
            'Last home game: just the most recent one (date in the table). Cup, friendlies and scrimmages excluded. '
            'Revenue = real attendance from each boxscore &times; the ticket price '
            'in force that day. Price/crowd vs median: the team\'s realized ticket price and crowd in that tier relative to the '
            'league median for the same window; whichever is bigger by more than ~16% is the revenue driver. Fill is against the capacity on each game day, '
            'so a recent expansion shows as more seats now than the fill implies. In the Total category, price is the arena-wide '
            'average (seat-weighted list price now, revenue per fan vs. median), so it reflects seat mix as well as pricing - '
            'an arena with more courtside and luxury seats reads as "price" even at ordinary per-tier prices.'
            + (' <b style="color:var(--ink)">*</b> Some past games pre-date this tracker\'s price history and are valued at the '
               'earliest recorded price, so those totals are estimates until the daily history fills in.' if any_est else '')
            + '</p>')
    return f'<div class="la-wrap"><div class="la-tabs">{body}</div>{foot}</div>'


# ---------------------------------------------------------------------------
# Next game analysis tab
# ---------------------------------------------------------------------------
# Per Tom (2026-11-23): the Next Game tab only takes regular-season, TV,
# rival and playoff matches into account. schedule.aspx types seen so far:
# "league.rs" (regular season), "league.rs.tv" (TV), "league.quarterfinal",
# "league.semifinal", "league.final" (playoffs). Deliberately NOT counted:
# "league.relegation", cup, private league (pl.*), friendlies, scrimmages,
# BBM. No rival-flagged match type has appeared in the stored data yet, so
# any type with a "rival" segment counts, whatever its family - an
# assumption to confirm once a real rival game shows up in the schedule.
NEXT_GAME_PLAYOFF_ROUNDS = {"quarterfinal", "semifinal", "final"}
NEXT_GAME_RECENT_N = 5

def counts_for_next_game(match_type):
    parts = (match_type or "").lower().split(".")
    if "rival" in parts:
        return True
    return len(parts) >= 2 and parts[0] == "league" and (parts[1] == "rs" or parts[1] in NEXT_GAME_PLAYOFF_ROUNDS)

def _next_game_type_label(match_type):
    parts = (match_type or "").lower().split(".")
    if "rival" in parts: return "Rival"
    if "tv" in parts: return "TV"
    if len(parts) >= 2 and parts[1] in NEXT_GAME_PLAYOFF_ROUNDS: return "Playoff " + parts[1]
    if len(parts) >= 2 and parts[1] == "rs": return "Regular season"
    return match_type or "?"

def _find_next_counted_game(schedule_root, our_team_id):
    for m in sorted(schedule_root.findall(".//match"), key=lambda m: m.get("start", "")):
        if not counts_for_next_game(m.get("type")):
            continue
        away, home = m.find("awayTeam"), m.find("homeTeam")
        if away is None or home is None:
            continue
        if away.findtext("score") is not None and home.findtext("score") is not None:
            continue  # already played
        away_id, home_id = away.get("id"), home.get("id")
        if our_team_id not in (away_id, home_id):
            continue
        is_home = home_id == our_team_id
        opp = away if is_home else home
        return {"matchid": m.get("id"), "start": m.get("start", ""), "type": m.get("type"),
                "type_label": _next_game_type_label(m.get("type")), "is_home": is_home,
                "opp_id": opp.get("id"), "opp_name": team_name(opp) or "?"}
    return None

def _team_recent_counted_form(session, conn, team_id, name, recent_n=NEXT_GAME_RECENT_N):
    """Averages + per-game rows over a team's last `recent_n` finished
    counted games (counts_for_next_game). Reuses the same boxscore-rating
    cache (match_ratings) as the power rankings."""
    finished = _fetch_finished_matches(session, team_id, counts=counts_for_next_game)
    recent = finished[-recent_n:]
    summary = _rate_team_recent_form(session, conn, {"id": team_id, "name": name}, {team_id: recent}, recent_n)
    cached = load_cached_match_ratings(conn, team_id, [m["matchid"] for m in recent])
    games = []
    for m in reversed(recent):  # newest first
        r = cached.get(m["matchid"]) or {}
        games.append({"date": local_date(m["start"]), "type_label": _next_game_type_label(m.get("type")),
                      "is_home": m["is_home"], "opponent": r.get("opponent_name"),
                      "team_score": m["team_score"], "opp_score": m["opp_score"],
                      **{k: r.get(k) for k in RATING_CATEGORY_KEYS}})
    return {"summary": summary, "games": games}

def _fetch_team_roster_rows(session, team_id):
    root = fetch(session, "roster.aspx", {"teamid": team_id})
    rows = []
    for p in root.findall(".//player"):
        name = f"{p.findtext('firstName') or ''} {p.findtext('lastName') or ''}".strip()
        def num(tag):
            try: return float(p.findtext(tag))
            except (TypeError, ValueError): return None
        skills_el = p.find("skills")
        skills = {}
        if skills_el is not None:
            for key, _label in SKILL_DISPLAY_COLUMNS:
                v = skills_el.findtext(key)
                if v is not None:
                    skills[key] = v
        rows.append({"playerid": p.get("id"), "name": name, "position": p.findtext("bestPosition"),
                     "age": p.findtext("age"), "height": p.findtext("height"),
                     "salary": num("salary"), "dmi": num("dmi"), "skills": skills})
    rows.sort(key=lambda r: (r["salary"] is None, -(r["salary"] or 0)))
    return rows

def fetch_next_game_analysis(session, conn, schedule_root, our_team_id, our_name, recent_n=NEXT_GAME_RECENT_N):
    game = _find_next_counted_game(schedule_root, our_team_id)
    if game is None:
        return {"game": None}
    us = _team_recent_counted_form(session, conn, our_team_id, our_name, recent_n)
    them = _team_recent_counted_form(session, conn, game["opp_id"], game["opp_name"], recent_n)
    try:
        opp_roster = _fetch_team_roster_rows(session, game["opp_id"])
    except (BBApiError, requests.RequestException):
        opp_roster = None
    conn.commit()
    return {"game": game, "recent_n": recent_n, "us": us, "them": them, "opp_roster": opp_roster}

# Attack-vs-defense pairings for the matchup table: each side's scoring
# rating is read against the other side's matching defense rating.
NEXT_GAME_MATCHUPS = [
    ("Our outside scoring vs their outside defense", "us", "outside_scoring", "them", "outside_defense"),
    ("Our inside scoring vs their inside defense", "us", "inside_scoring", "them", "inside_defense"),
    ("Their outside scoring vs our outside defense", "them", "outside_scoring", "us", "outside_defense"),
    ("Their inside scoring vs our inside defense", "them", "inside_scoring", "us", "inside_defense"),
    ("Rebounding", "us", "rebounding", "them", "rebounding"),
    ("Offensive flow", "us", "offensive_flow", "them", "offensive_flow"),
]

def _fmt_rating(v):
    return f"{v:.1f}" if isinstance(v, (int, float)) else "&ndash;"

def _edge_html(ours, theirs, our_side_first=True):
    """`ours`/`theirs` from OUR point of view: positive = good for us."""
    if not isinstance(ours, (int, float)) or not isinstance(theirs, (int, float)):
        return '<span class="block-note">no data</span>'
    d = ours - theirs
    if abs(d) < 0.25:
        return '<span class="mono">even</span>'
    color = "var(--positive)" if d > 0 else "var(--negative)"
    who = "Us" if d > 0 else "Them"
    return f'<b class="mono" style="color:{color}">{who} +{abs(d):.1f}</b>'

def auto_next_game_html(data):
    ng = data.get("next_game") or {}
    game = ng.get("game")
    if not game:
        return '<p class="block-note">No upcoming regular-season, TV, rival or playoff game on the schedule.</p>'
    n = ng.get("recent_n", NEXT_GAME_RECENT_N)
    us_sum = (ng.get("us") or {}).get("summary") or {}
    them_sum = (ng.get("them") or {}).get("summary") or {}
    where = "Home" if game["is_home"] else "Away"
    when = local_datetime(game["start"])
    head = (f'<div class="stat-row" style="margin-top:12px;">'
            f'<div class="stat-card"><div class="label">Opponent</div><div class="value" style="font-size:18px;">{esc(game["opp_name"])}</div>'
            f'<div class="foot">{where} &middot; {esc(game["type_label"])}</div></div>'
            f'<div class="stat-card"><div class="label">Tip-off</div><div class="value" style="font-size:16px;">{esc(when)}</div><div class="foot">Bras&iacute;lia time</div></div>'
            f'<div class="stat-card"><div class="label">Our last {n}</div><div class="value">{esc(us_sum.get("recent_record") or "N/A")}</div>'
            f'<div class="foot">avg rating {_fmt_rating(us_sum.get("composite"))}</div></div>'
            f'<div class="stat-card"><div class="label">Their last {n}</div><div class="value">{esc(them_sum.get("recent_record") or "N/A")}</div>'
            f'<div class="foot">avg rating {_fmt_rating(them_sum.get("composite"))}</div></div></div>')

    scope_tip = info_tip(f'<span class="tag tag-calc">Calculated</span> Average boxscore team ratings over each side\'s last {n} finished '
                         'regular-season, TV, rival and playoff games (relegation, cup, private league, friendlies and scrimmages excluded). '
                         'Edge = difference between the two averages; gaps under 0.25 read as even.')
    cat_rows = "".join(
        f'<tr><td>{esc(RATING_LABELS[k])}</td><td class="num">{_fmt_rating(us_sum.get(k))}</td>'
        f'<td class="num">{_fmt_rating(them_sum.get(k))}</td><td class="num">{_edge_html(us_sum.get(k), them_sum.get(k))}</td></tr>'
        for k in RATING_CATEGORY_KEYS)
    ratings = (f'<section class="block"><div class="block-head"><h2>Ratings head-to-head{scope_tip}</h2>'
               f'<span class="auto-badge">Auto-updated daily</span></div>'
               f'<div style="overflow-x:auto;"><table style="min-width:420px;"><thead><tr><th>Category</th><th class="num">Us</th>'
               f'<th class="num">{esc(game["opp_name"])}</th><th class="num">Edge</th></tr></thead><tbody>{cat_rows}</tbody></table></div>')
    side = {"us": us_sum, "them": them_sum}
    mu_rows = ""
    for label, a_side, a_key, b_side, b_key in NEXT_GAME_MATCHUPS:
        a, b = side[a_side].get(a_key), side[b_side].get(b_key)
        ours, theirs = (a, b) if a_side == "us" else (b, a)
        mu_rows += (f'<tr><td>{esc(label)}</td><td class="num">{_fmt_rating(a)}</td><td class="num">{_fmt_rating(b)}</td>'
                    f'<td class="num">{_edge_html(ours, theirs)}</td></tr>')
    mu_tip = info_tip('<span class="tag tag-rec">[Inference]</span> Reads each side\'s scoring rating against the other side\'s matching '
                      'defense rating. BuzzerBeater ratings are not guaranteed to be on directly comparable scales across categories, '
                      'so treat these as a rough guide.')
    ratings += (f'<h3 style="margin:22px 0 6px;">Attack vs defense{mu_tip}</h3>'
                f'<div style="overflow-x:auto;"><table style="min-width:420px;"><thead><tr><th>Matchup</th><th class="num">Attack</th>'
                f'<th class="num">Defense</th><th class="num">Edge</th></tr></thead><tbody>{mu_rows}</tbody></table></div></section>')

    def form_table(games):
        if not games:
            return '<p class="block-note">No counted games yet.</p>'
        rows = ""
        for g in games:
            ts, os_ = g.get("team_score"), g.get("opp_score")
            res = ""
            if isinstance(ts, int) and isinstance(os_, int):
                won = ts > os_
                res = f'<b style="color:{"var(--positive)" if won else "var(--negative)"}">{"W" if won else "L"}</b> {ts}-{os_}'
            rows += (f'<tr><td class="mono" style="white-space:nowrap;">{esc(g["date"])}</td><td>{"vs" if g["is_home"] else "@"} {esc(g.get("opponent") or "?")}</td>'
                     f'<td>{esc(g["type_label"])}</td><td class="num">{res}</td>'
                     + "".join(f'<td class="num">{_fmt_rating(g.get(k))}</td>' for k in RATING_CATEGORY_KEYS) + '</tr>')
        heads = "".join(f'<th class="num">{esc(RATING_LABELS[k])}</th>' for k in RATING_CATEGORY_KEYS)
        return (f'<div style="overflow-x:auto;"><table style="min-width:820px;"><thead><tr><th>Date</th><th>Opponent</th><th>Type</th>'
                f'<th class="num">Result</th>{heads}</tr></thead><tbody>{rows}</tbody></table></div>')

    form_tip = info_tip(f'<span class="tag tag-official">Official API</span> Their last {n} counted games, newest first, with their own boxscore ratings.')
    form = (f'<section class="block"><div class="block-head"><h2>{esc(game["opp_name"])} &mdash; recent form{form_tip}</h2>'
            f'<span class="auto-badge">Auto-updated daily</span></div>'
            + form_table((ng.get("them") or {}).get("games") or [])
            + f'<h3 style="margin:22px 0 6px;">Our recent form</h3>'
            + form_table((ng.get("us") or {}).get("games") or []) + '</section>')

    roster = ng.get("opp_roster")
    if roster is None:
        roster_html = '<p class="block-note">Opponent roster could not be fetched this run.</p>'
    elif not roster:
        roster_html = '<p class="block-note">Opponent roster is empty.</p>'
    else:
        skill_keys = [k for k, _ in SKILL_DISPLAY_COLUMNS if any(k in r["skills"] for r in roster)]
        skill_heads = "".join(f'<th class="num">{esc(lbl)}</th>' for k, lbl in SKILL_DISPLAY_COLUMNS if k in skill_keys)
        rows = ""
        for r in roster:
            dmi_str = f'{r["dmi"]:,.0f}' if r.get("dmi") is not None else ""
            rows += (f'<tr><td>{esc(r["name"])}</td><td>{esc(r.get("position") or "")}</td><td class="num">{esc(r.get("age") or "")}</td>'
                     f'<td class="num">{esc(height_str(r["height"]) if r.get("height") else "")}</td>'
                     f'<td class="num">{money_html(r["salary"]) if r.get("salary") is not None else ""}</td>'
                     f'<td class="num">{dmi_str}</td>'
                     + "".join(f'<td class="num">{esc(r["skills"].get(k, ""))}</td>' for k in skill_keys) + '</tr>')
        min_w = 620 + 70 * len(skill_keys)
        roster_html = (f'<div style="overflow-x:auto;"><table style="min-width:{min_w}px;"><thead><tr><th>Player</th><th>Pos</th>'
                       f'<th class="num">Age</th><th class="num">Height</th><th class="num">Salary</th><th class="num">DMI</th>{skill_heads}'
                       f'</tr></thead><tbody>{rows}</tbody></table></div>')
    roster_tip = info_tip('<span class="tag tag-official">Official API</span> roster.aspx for the opponent, sorted by salary. Columns the API does not return for other teams are left out.')
    roster_sec = (f'<section class="block"><div class="block-head"><h2>{esc(game["opp_name"])} &mdash; roster{roster_tip}</h2>'
                  f'<span class="auto-badge">Auto-updated daily</span></div>{roster_html}</section>')
    return head + ratings + form + roster_sec


# ---------------------------------------------------------------------------
# League Top Players tab
# ---------------------------------------------------------------------------
# Per Tom (2026-11-26): a "League Top Players" tab with one section per
# metric, each the top 15 players in our league (both conferences), sortable,
# our own players highlighted. Game stats count league regular season AND
# playoffs (the "league" match family, same as power rankings - no cup,
# friendlies, B3, BBM or private leagues), totalled from each finished
# game's boxscore.aspx player lines. Refreshed with the daily snapshot; a
# finished game's boxscore is fetched once and cached in league_player_games.
# teamstats.aspx was not used: per third-party API notes it covers the
# regular season only, and Tom asked for playoffs too.
LEAGUE_TOP_N = 15
# Per Tom (2026-11-26): every table only lists players who have played at
# least one league game this season AND are still on the roster of the team
# they played for (the team of their most recent counted game). No minimum
# share of team games.
# Per Tom (2026-11-26): every table only considers players whose current
# salary is in the top 20% of all players on league rosters (salary at or
# above the 80th percentile). Players no longer on a league roster have no
# current salary, so they drop out too.
LEAGUE_SALARY_PERCENTILE = 80  # top 20% (Tom, 2026-11-26; was 75)

def _percentile(vals, pct):
    """Linear-interpolated percentile (same method as numpy's default)."""
    vals = sorted(vals)
    if not vals:
        return None
    k = (len(vals) - 1) * pct / 100
    lo = int(k)
    hi = min(lo + 1, len(vals) - 1)
    return vals[lo] + (vals[hi] - vals[lo]) * (k - lo)

# Shooting % leaderboards also need a minimum volume per game played.
LEAGUE_MIN_ATTEMPTS_PER_GAME = {"fg_pct": 3.0, "tp_pct": 1.0, "ft_pct": 1.0}
BOX_PERF_KEYS = ("fgm", "fga", "tpm", "tpa", "ftm", "fta", "oreb", "reb", "ast", "to", "stl", "blk", "pf", "pts")

def _parse_boxscore_player_lines(box_root):
    """Every player line in a boxscore: (team_id, player_id, name, stats).
    stats holds total minutes, minutes by position and the <performance>
    counting stats. A player with 0 minutes is kept (DNP) but does not count
    as a game played later on."""
    out = []
    for team_el in (box_root.find(".//awayTeam"), box_root.find(".//homeTeam")):
        if team_el is None or not team_el.get("id"):
            continue
        for p in team_el.findall(".//boxscore/player"):
            pid = p.get("id")
            if not pid:
                continue
            name = f'{p.findtext("firstName") or ""} {p.findtext("lastName") or ""}'.strip() or (p.findtext("name") or "").strip()
            stats = {"min_by_pos": {}}
            mins_el = p.find("minutes")
            total_min = 0.0
            for pos in ALL_POSITIONS:
                try: v = float(mins_el.findtext(pos) or 0) if mins_el is not None else 0.0
                except (TypeError, ValueError): v = 0.0
                stats["min_by_pos"][pos] = v
                total_min += v
            stats["min"] = total_min
            perf = p.find("performance")
            for k in BOX_PERF_KEYS:
                try: stats[k] = float(perf.findtext(k)) if perf is not None and perf.findtext(k) is not None else 0.0
                except (TypeError, ValueError): stats[k] = 0.0
            stats["has_performance"] = perf is not None
            out.append((team_el.get("id"), pid, name, stats))
    return out

def _league_season_matches(session, division_rows):
    """Finished league-family matches this season, deduped across every
    league team's schedule.aspx, plus each team's games-played count."""
    matches, team_games = {}, {}
    for t in division_rows:
        tid = t.get("id")
        if not tid:
            continue
        finished = _fetch_finished_matches(session, tid)
        team_games[tid] = len(finished)
        for m in finished:
            matches.setdefault(m["matchid"], {"date": m["start"][:10], "type": m["type"]})
    return matches, team_games

def _efficiency(s):
    """Standard box-score efficiency: PTS + REB + AST + STL + BLK - missed FG - missed FT - TO."""
    return (s["pts"] + s["reb"] + s["ast"] + s["stl"] + s["blk"]
            - (s["fga"] - s["fgm"]) - (s["fta"] - s["ftm"]) - s["to"])

def fetch_league_top_players(session, conn, division_rows, our_team_id):
    matches, team_games = _league_season_matches(session, division_rows)
    done = {r[0] for r in conn.execute("SELECT matchid FROM league_boxscores_fetched")}
    fetched_now = 0
    for matchid, info in matches.items():
        if matchid in done:
            continue
        try:
            box = fetch(session, "boxscore.aspx", {"matchid": matchid})
        except (BBApiError, requests.RequestException):
            continue
        for team_id, pid, name, stats in _parse_boxscore_player_lines(box):
            conn.execute("INSERT OR REPLACE INTO league_player_games (matchid, player_id, team_id, player_name, match_date, match_type, stats_json) "
                         "VALUES (?, ?, ?, ?, ?, ?, ?)", (matchid, pid, team_id, name, info["date"], info["type"], json.dumps(stats)))
        conn.execute("INSERT OR REPLACE INTO league_boxscores_fetched (matchid) VALUES (?)", (matchid,))
        fetched_now += 1
    conn.commit()

    team_names = {t["id"]: t.get("name") for t in division_rows if t.get("id")}
    # Current rosters: salary, DMI, age and position for every
    # player in the league (roster.aspx returns these for other teams too).
    roster_players = {}
    for tid in team_names:
        try:
            root = fetch(session, "roster.aspx", {"teamid": tid})
        except (BBApiError, requests.RequestException):
            continue
        for p in root.findall(".//player"):
            pid = p.get("id")
            if not pid:
                continue
            def num(tag):
                try: return float(p.findtext(tag))
                except (TypeError, ValueError): return None
            roster_players[pid] = {
                "id": pid, "team_id": tid, "is_us": tid == our_team_id,
                "name": f'{p.findtext("firstName") or ""} {p.findtext("lastName") or ""}'.strip(),
                "position": p.findtext("bestPosition"), "age": num("age"), "salary": num("salary"),
                "dmi": num("dmi"),
            }

    # Aggregate only this season's matchids - the cache keeps older seasons'
    # lines, but schedule.aspx only lists the current season.
    season_ids = set(matches)
    agg = {}
    for matchid, pid, team_id, name, match_date, stats_json in conn.execute(
            "SELECT matchid, player_id, team_id, player_name, match_date, stats_json FROM league_player_games"):
        if matchid not in season_ids:
            continue
        s = json.loads(stats_json)
        if s.get("min", 0) <= 0:
            continue
        a = agg.setdefault(pid, {"id": pid, "name": name, "team_id": team_id, "last_date": "", "games": 0,
                                 "min": 0.0, "min_by_pos": {pos: 0.0 for pos in ALL_POSITIONS},
                                 **{k: 0.0 for k in BOX_PERF_KEYS}})
        a["games"] += 1
        a["min"] += s.get("min", 0)
        for pos in ALL_POSITIONS:
            a["min_by_pos"][pos] += (s.get("min_by_pos") or {}).get(pos, 0)
        for k in BOX_PERF_KEYS:
            a[k] += s.get(k, 0)
        if (match_date or "") >= a["last_date"]:
            a["last_date"], a["team_id"] = match_date or "", team_id
            if name: a["name"] = name

    salary_cutoff = _percentile([r["salary"] for r in roster_players.values() if r.get("salary") is not None],
                                LEAGUE_SALARY_PERCENTILE)
    for r in roster_players.values():
        r["top_salary"] = salary_cutoff is not None and r.get("salary") is not None and r["salary"] >= salary_cutoff

    stat_players = []
    for pid, a in agg.items():
        g = a["games"]
        r = roster_players.get(pid, {})
        pos = r.get("position") or max(a["min_by_pos"], key=a["min_by_pos"].get)
        still_on_team = bool(r) and r.get("team_id") == a["team_id"]
        if still_on_team:
            r["played"] = True
        stat_players.append({
            "id": pid, "name": r.get("name") or a["name"] or pid, "team_id": a["team_id"],
            "team": team_names.get(a["team_id"], ""), "is_us": a["team_id"] == our_team_id,
            "position": pos, "games": g, "salary": r.get("salary"), "top_salary": bool(r.get("top_salary")),
            "qualified": g >= 1 and still_on_team,
            "mpg": a["min"] / g, "ppg": a["pts"] / g, "rpg": a["reb"] / g, "orpg": a["oreb"] / g,
            "apg": a["ast"] / g, "spg": a["stl"] / g, "bpg": a["blk"] / g, "topg": a["to"] / g,
            "eff": _efficiency(a) / g,
            "fgm_pg": a["fgm"] / g, "fga_pg": a["fga"] / g, "tpm_pg": a["tpm"] / g, "tpa_pg": a["tpa"] / g,
            "ftm_pg": a["ftm"] / g, "fta_pg": a["fta"] / g,
            "fg_pct": a["fgm"] / a["fga"] * 100 if a["fga"] else None,
            "tp_pct": a["tpm"] / a["tpa"] * 100 if a["tpa"] else None,
            "ft_pct": a["ftm"] / a["fta"] * 100 if a["fta"] else None,
        })
    for r in roster_players.values():
        r["team"] = team_names.get(r["team_id"], "")
    return {"players": stat_players, "roster": list(roster_players.values()),
            "games_counted": len(season_ids), "salary_cutoff": salary_cutoff,
            "boxscores_fetched_this_run": fetched_now,
            "has_performance": any(p["ppg"] or p["rpg"] for p in stat_players)}

# (key, section title, value key, value header, format, extra-filter)
LEAGUE_STAT_SECTIONS = [
    ("ppg", "Points per game", "ppg", "PPG", "{:.1f}"),
    ("rpg", "Rebounds per game", "rpg", "RPG", "{:.1f}"),
    ("apg", "Assists per game", "apg", "APG", "{:.1f}"),
    ("spg", "Steals per game", "spg", "SPG", "{:.1f}"),
    ("bpg", "Blocks per game", "bpg", "BPG", "{:.1f}"),
    ("eff", "Efficiency per game", "eff", "EFF", "{:.1f}"),
    ("fg_pct", "Field goal %", "fg_pct", "FG%", "{:.1f}%"),
    ("tp_pct", "3-point %", "tp_pct", "3P%", "{:.1f}%"),
    ("ft_pct", "Free throw %", "ft_pct", "FT%", "{:.1f}%"),
    ("mpg", "Minutes per game", "mpg", "MPG", "{:.1f}"),
]
LEAGUE_ROSTER_SECTIONS = [
    ("salary", "Highest salary", "salary"),
    ("dmi", "Highest DMI", "dmi"),
]
LEAGUE_CONTEXT_COLS = [("mpg", "MPG"), ("ppg", "PPG"), ("rpg", "RPG"), ("apg", "APG"), ("eff", "EFF")]
LEAGUE_SHOT_COLS = {"fg_pct": ("fgm_pg", "fga_pg", "FGM-FGA"), "tp_pct": ("tpm_pg", "tpa_pg", "3PM-3PA"),
                    "ft_pct": ("ftm_pg", "fta_pg", "FTM-FTA")}

def _ltp_row_attrs(is_us):
    return ' class="us" style="background:var(--positive-soft);"' if is_us else ''

def _ltp_you(is_us):
    return ' <span class="tag tag-official" style="margin-left:4px;">Us</span>' if is_us else ''

def _ltp_our_best_note(ranked, top_n, label_fn):
    if any(p["is_us"] for p in ranked[:top_n]):
        return ''
    for i, p in enumerate(ranked, start=1):
        if p["is_us"]:
            return f'<p class="block-note" style="margin-top:6px;">Our best: {esc(p["name"])} &middot; #{i} &middot; {label_fn(p)}</p>'
    return '<p class="block-note" style="margin-top:6px;">None of our players qualify for this table (top-20% salary, at least one game for their current team, plus the shooting-attempt minimums).</p>'

def _ltp_stat_table(players, key, val_key, header, fmt):
    pool = _ltp_stat_pool(players, key, val_key)
    ranked = sorted(pool, key=lambda p: (-p[val_key], -p["games"], p["name"]))
    if not ranked:
        return '<p class="block-note">No qualified players yet.</p>'
    ctx = [(k, h) for k, h in LEAGUE_CONTEXT_COLS if k != val_key]
    shot = LEAGUE_SHOT_COLS.get(key)
    heads = ['<th class="num sortable" data-col="0">#</th>', '<th class="sortable" data-col="1">Player</th>',
             '<th class="sortable" data-col="2">Team</th>', '<th class="sortable" data-col="3">Pos</th>',
             '<th class="num sortable" data-col="4">GP</th>', f'<th class="num sortable" data-col="5">{esc(header)}</th>']
    col = 6
    if shot:
        heads.append(f'<th class="num sortable" data-col="{col}">{shot[2]} / g</th>'); col += 1
    for _, h in ctx:
        heads.append(f'<th class="num sortable" data-col="{col}">{h}</th>'); col += 1
    rows = ""
    for i, p in enumerate(ranked[:LEAGUE_TOP_N], start=1):
        cells = (f'<td class="num">{i}</td><td>{esc(p["name"])}{_ltp_you(p["is_us"])}</td><td>{esc(p["team"])}</td>'
                 f'<td>{esc(p["position"] or "")}</td><td class="num">{p["games"]}</td>'
                 f'<td class="num"><b>{fmt.format(p[val_key])}</b></td>')
        if shot:
            cells += f'<td class="num">{p[shot[0]]:.1f}-{p[shot[1]]:.1f}</td>'
        cells += "".join(f'<td class="num">{p[k]:.1f}</td>' for k, _ in ctx)
        rows += f'<tr{_ltp_row_attrs(p["is_us"])}>{cells}</tr>'
    note = _ltp_our_best_note(ranked, LEAGUE_TOP_N, lambda p: f'{fmt.format(p[val_key])} {esc(header)}')
    return (f'<div class="tbl-scroll"><table><thead><tr>{"".join(heads)}</tr></thead><tbody>{rows}</tbody></table></div>{note}')

# Per Tom (2026-11-26): a toggle that switches every Top-15 tab to
# <stat> per salary, re-ranked by that ratio. Expressed per $1,000/week of
# salary so the numbers are readable. Not offered for shooting % (a
# percentage per dollar means nothing) or for Salary itself.
LEAGUE_PER_SALARY_UNIT = 1000
LEAGUE_NO_PER_SALARY = {"fg_pct", "tp_pct", "ft_pct", "salary"}

def _ltp_per_salary_table(rows, val_key, header, fmt_ratio, fmt_raw, raw_label=None):
    """rows: dicts with name/team/position/is_us/salary and val_key (and
    optionally games). Ranked by val_key / (salary / $1k)."""
    pool = [p for p in rows if p.get(val_key) is not None and p.get("salary")]
    for p in pool:
        p["_per_k"] = p[val_key] / (p["salary"] / LEAGUE_PER_SALARY_UNIT)
    ranked = sorted(pool, key=lambda p: (-p["_per_k"], p["name"]))
    if not ranked:
        return '<p class="block-note">No qualified players yet.</p>'
    has_gp = "games" in ranked[0]
    heads = ['#', 'Player', 'Team', 'Pos'] + (['GP'] if has_gp else []) + ['Salary', f'{header} per $1k', raw_label or header]
    num_cols = {0} | set(range(4, len(heads)))
    th = "".join(f'<th class="{"num " if i in num_cols else ""}sortable" data-col="{i}">{esc(h)}</th>' for i, h in enumerate(heads))
    body = ""
    for i, p in enumerate(ranked[:LEAGUE_TOP_N], start=1):
        body += (f'<tr{_ltp_row_attrs(p["is_us"])}><td class="num">{i}</td><td>{esc(p["name"])}{_ltp_you(p["is_us"])}</td>'
                 f'<td>{esc(p["team"])}</td><td>{esc(p.get("position") or "")}</td>'
                 + (f'<td class="num">{p["games"]}</td>' if has_gp else '')
                 + f'<td class="num">{money_html(p["salary"])}</td><td class="num"><b>{fmt_ratio.format(p["_per_k"])}</b></td>'
                 f'<td class="num">{fmt_raw.format(p[val_key])}</td></tr>')
    note = _ltp_our_best_note(ranked, LEAGUE_TOP_N, lambda p: f'{fmt_ratio.format(p["_per_k"])} {esc(header)} per $1k')
    for p in pool:
        p.pop("_per_k", None)
    return f'<div class="tbl-scroll"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>{note}'

def _ltp_stat_pool(players, key, val_key):
    pool = [p for p in players if p["qualified"] and p.get("top_salary") and p.get(val_key) is not None]
    if key in LEAGUE_MIN_ATTEMPTS_PER_GAME:
        att_key = LEAGUE_SHOT_COLS[key][1]
        pool = [p for p in pool if p[att_key] >= LEAGUE_MIN_ATTEMPTS_PER_GAME[key]]
    return pool

def _ltp_roster_value(p, val_key):
    if val_key == "salary": return money_html(p["salary"])
    return f'{p["dmi"]:,.0f}'

def _ltp_roster_table(roster, val_key):
    ranked = sorted((p for p in roster if p.get("top_salary") and p.get("played") and p.get(val_key) is not None),
                    key=lambda p: (-p[val_key], -(p.get("dmi") or 0), p["name"]))
    if not ranked:
        return '<p class="block-note">No roster data this run.</p>'
    cols = [("salary", "Salary"), ("dmi", "DMI")]
    heads = ('<th class="num sortable" data-col="0">#</th><th class="sortable" data-col="1">Player</th>'
             '<th class="sortable" data-col="2">Team</th><th class="sortable" data-col="3">Pos</th>'
             '<th class="num sortable" data-col="4">Age</th>'
             + "".join(f'<th class="num sortable" data-col="{5 + i}">{h}</th>' for i, (_, h) in enumerate(cols)))
    rows = ""
    for i, p in enumerate(ranked[:LEAGUE_TOP_N], start=1):
        age = f'{p["age"]:.0f}' if p.get("age") is not None else ""
        vals = ""
        for k, _ in cols:
            v = _ltp_roster_value(p, k) if p.get(k) is not None else ""
            vals += f'<td class="num">{"<b>" + v + "</b>" if k == val_key else v}</td>'
        rows += (f'<tr{_ltp_row_attrs(p["is_us"])}><td class="num">{i}</td><td>{esc(p["name"])}{_ltp_you(p["is_us"])}</td>'
                 f'<td>{esc(p["team"])}</td><td>{esc(p.get("position") or "")}</td><td class="num">{age}</td>{vals}</tr>')
    note = _ltp_our_best_note(ranked, LEAGUE_TOP_N, lambda p: _ltp_roster_value(p, val_key))
    return f'<div class="tbl-scroll"><table><thead><tr>{heads}</tr></thead><tbody>{rows}</tbody></table></div>{note}'

def _ltp_not_played_table(roster):
    """Per Tom (2026-11-26): top-20%-salary players on a league roster who
    haven't played a counted league game for their current team yet - shown
    first on the tab, all of them (no top-15 cut), highest salary first."""
    waiting = sorted((p for p in roster if p.get("top_salary") and not p.get("played")),
                     key=lambda p: (-(p.get("salary") or 0), p["name"]))
    if not waiting:
        return '<p class="block-note">Every top-20% salary player has already played for their current team.</p>'
    cols = [("salary", "Salary"), ("dmi", "DMI")]
    heads = ('<th class="sortable" data-col="0">Player</th><th class="sortable" data-col="1">Team</th>'
             '<th class="sortable" data-col="2">Pos</th><th class="num sortable" data-col="3">Age</th>'
             + "".join(f'<th class="num sortable" data-col="{4 + i}">{h}</th>' for i, (_, h) in enumerate(cols)))
    rows = ""
    for p in waiting:
        age = f'{p["age"]:.0f}' if p.get("age") is not None else ""
        vals = "".join(f'<td class="num">{_ltp_roster_value(p, k) if p.get(k) is not None else ""}</td>' for k, _ in cols)
        rows += (f'<tr{_ltp_row_attrs(p["is_us"])}><td>{esc(p["name"])}{_ltp_you(p["is_us"])}</td><td>{esc(p["team"])}</td>'
                 f'<td>{esc(p.get("position") or "")}</td><td class="num">{age}</td>{vals}</tr>')
    return f'<div class="tbl-scroll"><table><thead><tr>{heads}</tr></thead><tbody>{rows}</tbody></table></div>'

# Toggle pane labels for the ranked tables (short, for the pill nav).
LEAGUE_TOGGLE_LABELS = {  # Salary is shown first (Tom, 2026-11-26)
                        "ppg": "Points", "rpg": "Rebounds", "apg": "Assists", "spg": "Steals", "bpg": "Blocks",
                        "eff": "Efficiency", "fg_pct": "FG%", "tp_pct": "3P%", "ft_pct": "FT%", "mpg": "Minutes",
                        "salary": "Salary", "dmi": "DMI"}

def auto_league_top_players_html(data):
    """Per Tom (2026-11-26): minimum salary shown at the top, then the
    yet-to-play table, then one toggle (pill nav, CSS radios like the
    league arena benchmark) switching between the ranked top-15 tables.
    Every player on the tab is in the top 20% of league salaries."""
    ltp = data.get("league_top_players")
    if not ltp:
        return '<p class="block-note">League player data not available this run.</p>'
    players, roster = ltp.get("players") or [], ltp.get("roster") or []
    cutoff = ltp.get("salary_cutoff")
    head = ('<div class="eyebrow" style="margin:8px 0 2px;">Minimum salary considered</div>'
            f'<div style="font-size:26px;font-weight:600;margin-bottom:6px;">{money_html(cutoff) + "/week" if cutoff is not None else "n/a"}</div>')

    not_played_tip = ('<span class="tag tag-official">Official API</span> Top-20% salary players on a league roster today who '
                      'have not played a league regular-season or playoff game for their current team this season.')
    not_played = (f'<section class="block" id="ltp-not-played"><div class="block-head"><h2>Top-salary players yet to play'
                  f'{info_tip(not_played_tip)}</h2></div>{_ltp_not_played_table(roster)}</section>')

    panes = []  # (key, html)
    if players and ltp.get("has_performance"):
        for key, title, val_key, header, fmt in LEAGUE_STAT_SECTIONS:
            note = ""
            if key in LEAGUE_MIN_ATTEMPTS_PER_GAME:
                att = LEAGUE_SHOT_COLS[key][2].split("-")[1]
                note = f'<p class="block-note" style="margin:0 0 8px;">Minimum {LEAGUE_MIN_ATTEMPTS_PER_GAME[key]:g} {att} per game played.</p>'
            if key == "eff":
                note = ('<p class="block-note" style="margin:0 0 8px;">Points + rebounds + assists + steals + blocks '
                        '&minus; missed field goals &minus; missed free throws &minus; turnovers, per game.</p>')
            raw = note + _ltp_stat_table(players, key, val_key, header, fmt)
            if key in LEAGUE_NO_PER_SALARY:
                per = (note + '<p class="block-note" style="margin:0 0 8px;">A shooting percentage per dollar of salary isn\'t meaningful, '
                       'so this tab shows the plain table in both modes.</p>' + _ltp_stat_table(players, key, val_key, header, fmt))
            else:
                per = note + _ltp_per_salary_table(_ltp_stat_pool(players, key, val_key), val_key, header, "{:.2f}", fmt)
            panes.append((key, raw, per))
    roster_eligible = [p for p in roster if p.get("top_salary") and p.get("played")]
    for key, title, val_key in LEAGUE_ROSTER_SECTIONS:
        raw = _ltp_roster_table(roster, val_key)
        if key in LEAGUE_NO_PER_SALARY:
            per = ('<p class="block-note" style="margin:0 0 8px;">Salary per salary is always 1, so this tab shows the plain '
                   'salary table in both modes.</p>' + raw)
        else:
            per = _ltp_per_salary_table(roster_eligible, val_key, "DMI", "{:,.0f}", "{:,.0f}")
        panes.append((key, raw, per))
    # Salary first, then the game stats, then DMI.
    order = {"salary": 0, "dmi": 2}
    panes.sort(key=lambda t: order.get(t[0], 1))
    stats_note = ''
    if not players:
        stats_note = '<p class="block-note">No finished league games this season yet.</p>'
    elif not ltp.get("has_performance"):
        stats_note = '<p class="block-note">The boxscores had no player performance lines, so only Salary and DMI are shown.</p>'
    radios = "".join(f'<input type="radio" name="ltp-stat" id="ltp-t-{k}" class="la-radio"{" checked" if i == 0 else ""}>'
                     for i, (k, _, _) in enumerate(panes))
    nav = "".join(f'<label for="ltp-t-{k}">{LEAGUE_TOGGLE_LABELS[k]}</label>' for k, _, _ in panes)
    body = "".join(f'<div class="ltp-pane ltp-p-{k}"><div class="ltp-raw">{r}</div><div class="ltp-per">{q}</div></div>'
                   for k, r, q in panes)
    mode_radios = ('<input type="radio" name="ltp-mode" id="ltp-m-raw" class="la-radio" checked>'
                   '<input type="radio" name="ltp-mode" id="ltp-m-per" class="la-radio">')
    mode_nav = ('<div class="la-nav ltp-mnav"><label for="ltp-m-raw">Raw numbers</label>'
                f'<label for="ltp-m-per">Per ${LEAGUE_PER_SALARY_UNIT:,} of salary</label></div>')
    ranked = (f'<section class="block" id="ltp-ranked"><div class="block-head"><h2>Top {LEAGUE_TOP_N}</h2></div>{stats_note}'
              f'<div class="ltp-tabs">{mode_radios}{radios}{mode_nav}<div class="la-nav ltp-nav">{nav}</div>'
              f'<div class="ltp-panes">{body}</div></div></section>')
    return head + not_played + ranked


# ---------------------------------------------------------------------------
# Cup (Manager Tools page, My League > Cup). Our own finished cup games from
# schedule.aspx, each boxscore fetched once into cup_matches/cup_player_games.
# The exact type string BBAPI uses for cup games is not confirmed yet, so any
# type whose family (text before the first ".") contains "cup" counts, and
# data["match_types_seen"] records every type in our schedule so the first
# real cup game can be checked against it.
def _is_cup_type(match_type):
    return "cup" in (match_type or "").lower().split(".")[0]

def fetch_cup_games(session, conn, schedule_root, our_team_id):
    done = {r[0] for r in conn.execute("SELECT matchid FROM cup_matches")}
    fetched_now = 0
    for m in schedule_root.findall(".//match"):
        mtype = m.get("type")
        if not _is_cup_type(mtype):
            continue
        matchid = m.get("id")
        away, home = m.find("awayTeam"), m.find("homeTeam")
        if not matchid or matchid in done or away is None or home is None:
            continue
        if away.findtext("score") is None or home.findtext("score") is None:
            continue  # not played yet
        try:
            box = fetch(session, "boxscore.aspx", {"matchid": matchid})
        except (BBApiError, requests.RequestException):
            continue
        date = (m.get("start") or "")[:10]
        rating = _parse_boxscore_team_rating(box, our_team_id, mtype) or {}
        is_home = home.get("id") == our_team_id
        opp_el = away if is_home else home
        try:
            ts = int((home if is_home else away).findtext("score")); os_ = int(opp_el.findtext("score"))
        except (TypeError, ValueError):
            ts, os_ = rating.get("team_score"), rating.get("opp_score")
        ratings = {k: rating.get(k) for k in ("outside_scoring", "inside_scoring", "outside_defense",
                                               "inside_defense", "rebounding", "offensive_flow")}
        conn.execute("INSERT OR REPLACE INTO cup_matches (matchid, team_id, match_date, match_type, opp_id, opp_name, is_home, "
                     "team_score, opp_score, ratings_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                     (matchid, our_team_id, date, mtype, opp_el.get("id"), team_name(opp_el), int(is_home), ts, os_, json.dumps(ratings)))
        for team_id, pid, name, stats in _parse_boxscore_player_lines(box):
            conn.execute("INSERT OR REPLACE INTO cup_player_games (matchid, player_id, team_id, player_name, match_date, stats_json) "
                         "VALUES (?, ?, ?, ?, ?, ?)", (matchid, pid, team_id, name, date, json.dumps(stats)))
        fetched_now += 1
    conn.commit()
    upcoming = []
    for m in schedule_root.findall(".//match"):
        away, home = m.find("awayTeam"), m.find("homeTeam")
        if _is_cup_type(m.get("type")) and away is not None and home is not None and away.findtext("score") is None:
            opp = away if home.get("id") == our_team_id else home
            upcoming.append({"start": m.get("start"), "type": m.get("type"), "is_home": home.get("id") == our_team_id,
                             "opp_id": opp.get("id"), "opp_name": team_name(opp)})
    total = conn.execute("SELECT COUNT(*) FROM cup_matches WHERE team_id=?", (our_team_id,)).fetchone()[0]
    return {"games": total, "fetched_this_run": fetched_now, "upcoming": upcoming}


def build_report(session, conn, team_key):
    teaminfo = fetch(session, "teaminfo.aspx")
    roster = fetch(session, "roster.aspx")
    economy = fetch(session, "economy.aspx")
    schedule = fetch(session, "schedule.aspx")
    standings = fetch(session, "standings.aspx")
    arena = fetch(session, "arena.aspx")
    our_team_id = teaminfo.find(".//team").get("id")
    position_minutes = fetch_weekly_position_minutes(session, schedule, our_team_id)
    staff_list = fetch_staff(session)
    data = extract_data(conn, team_key, teaminfo, roster, economy, schedule, standings, arena,
                         our_team_id, position_minutes, staff_list)
    try:
        data["power_rankings"] = fetch_division_power_rankings(session, conn, data["division_rows"])
    except (BBApiError, requests.RequestException):
        data["power_rankings"] = []
    # Our own recent-form rating average, independent of whether we're
    # actually in the top-N power-rankings group above (we often aren't) -
    # per Tom, the outlier cards should show the category leader's rating
    # against "my own average" regardless of standing. Always computed
    # fresh (not reused from the group's last-N-games entry even if we
    # happen to be in it), so it still exists on weeks our own row isn't
    # in the ranked pool. Same last-5 window as every other team.
    our_rating = None
    try:
        our_team_row = next((t for t in data["division_rows"] if t.get("is_us")), None)
        if our_team_row:
            our_schedule = {our_team_id: _fetch_finished_matches(session, our_team_id)}
            our_rating = _rate_team_recent_form(session, conn, our_team_row, our_schedule)
            if our_rating is not None:
                top_group_ids = {r["team_id"] for r in data["power_rankings"] if r.get("in_top_group")}
                our_rating["vs_top_win_pct"] = _win_pct_vs_group(our_team_id, our_schedule, top_group_ids)
                pool_composites = [r["composite"] for r in data["power_rankings"] if r.get("composite") is not None]
                composite_range = (min(pool_composites), max(pool_composites)) if pool_composites else None
                compute_power_scores([our_rating], composite_range=composite_range)
    except (BBApiError, requests.RequestException):
        our_rating = None
    our_overall_avg = compute_overall_avg(our_rating)
    data["our_rating"] = our_rating
    data["our_overall_avg"] = our_overall_avg
    top_group_rankings = [r for r in data["power_rankings"] if r.get("in_top_group")]
    data["ratings_watchlist"] = compute_ratings_watchlist(top_group_rankings, our_rating)
    try:
        data["league_arenas"] = fetch_league_arena_benchmark(session, conn, team_key, our_team_id,
                                                              data["division_rows"], data["now"][:10])
    except (BBApiError, requests.RequestException):
        data["league_arenas"] = None
    try:
        data["big_hires"] = detect_big_hires(session, conn, data["division_rows"], data["now"][:10])
    except (BBApiError, requests.RequestException):
        data["big_hires"] = []
    try:
        data["league_top_players"] = fetch_league_top_players(session, conn, data["division_rows"], our_team_id)
    except (BBApiError, requests.RequestException):
        data["league_top_players"] = None
    data["match_types_seen"] = sorted({m.get("type") for m in schedule.findall(".//match") if m.get("type")})
    try:
        data["cup"] = fetch_cup_games(session, conn, schedule, our_team_id)
    except (BBApiError, requests.RequestException, sqlite3.Error) as e:
        print(f"WARNING: cup fetch skipped: {e}")
        data["cup"] = None
    try:
        data["next_game"] = fetch_next_game_analysis(session, conn, schedule, our_team_id, data["team"]["name"])
    except (BBApiError, requests.RequestException):
        data["next_game"] = None
    # Full minutes of the previous training week (the daily run usually lands
    # before that week's last evening game, so its running total is short).
    try:
        prev_ws = most_recent_training_week_start(datetime.now(timezone.utc)) - timedelta(days=7)
        data["position_minutes_last_week"] = {
            "week_start": prev_ws.astimezone(BRASILIA_TZ).strftime("%Y-%m-%d"),
            "minutes": fetch_weekly_position_minutes(session, schedule, our_team_id, week_start_dt=prev_ws)}
    except (BBApiError, requests.RequestException):
        data["position_minutes_last_week"] = None
    try:
        data["conference_remaining"] = fetch_conference_remaining(session, data)
    except (BBApiError, requests.RequestException):
        data["conference_remaining"] = {}
    enrich_offline(conn, team_key, data)
    # Only overwrite the persisted roster snapshot after a fully successful
    # run, so a failed run can't corrupt the diff baseline for next time.
    save_roster_xml(conn, team_key, roster)
    return data
