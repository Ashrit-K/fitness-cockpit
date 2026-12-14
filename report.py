"""Build report.json — every series the editorial page renders.

Reads the raw Liftosaur exports and emits one file of pre-computed statistics.
Each function takes data and returns data, so the tests never touch the disk.
"""

import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from body_map import MUSCLE_TO_PARTS
from groups import (BROAD_GROUPS, CATEGORIES, GROUP_TO_CATEGORY, SYNERGIST_CREDIT,
                    VTAPER, groups_for, muscles_for, synergists_for, weighted_groups)
from landmarks import LANDMARKS, state
from patterns import DELT_HEADS, PATTERNS
from lifto_parse import (IN_CM, daily_weights, parse_length, parse_record,
                         ParseError)

# Liftosaur strips the local offset and stores every timestamp as +00:00.
# The log was recorded in India, so clock-time questions need this back.
IST = timedelta(hours=5, minutes=30)

# Duration, not repetitions. These pollute every rep and set statistic.
CARDIO = {"Incline Walking", "Elliptical Machine"}

# Loads on these are gym-specific and cannot be compared across years.
MACHINE_WORDS = ("Leverage Machine", "Machine", "Cable", "Pulldown", "Pushdown")

REP_BINS = [("1–5", 1, 5), ("6–8", 6, 8), ("9–12", 9, 12),
            ("13–20", 13, 20), ("21+", 21, 10 ** 6)]

DOW_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
               "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

MIN_E1RM_DAYS = 12      # a strength panel needs this many training days
E1RM_ACTIVE_DAYS = 84   # ...and must have been trained inside this window
MIN_LIFESPAN_SETS = 10  # rotation bars ignore anything rarer than this
BW_SET_SHARE = 0.8      # a movement is bodyweight at this share of 0 kg sets

# The current objective: reach this weight, hold strength, add muscle where
# possible. It is one number, not a range — low and high are kept equal so the
# page can still draw it as a line and the milestone list can end on it.
GOAL_KG = 64.0
GOAL_LOW_KG = GOAL_KG
GOAL_HIGH_KG = GOAL_KG
SLEEP_GOAL_MIN = 480    # 8h nightly sleep target

# The headline weight is a smoothed estimate, not the last reading. A scale is
# only good to about half a kilo and body weight swings on water and food, so a
# single number off one morning is the noisiest thing on the page. Seven days
# spans a full week of eating and training.
SMOOTH_WINDOW_DAYS = 7

# Fixed, evenly spaced markers on the way down from the peak.
MILESTONE_PCTS = [2.5, 5.0, 7.5]

# Height, in cm. Liftosaur has no height key and it does not change, so it is
# a constant rather than a measurement. It exists to make waist-to-height
# computable — the best-evidenced ratio on the page, and the one a tape alone
# cannot give. Update it only if it is actually wrong.
HEIGHT_CM = 166.0

# A tape read by hand is good to about a quarter inch. A weekly change smaller
# than that is the tape, not the body, so it is reported as flat.
TAPE_NOISE_CM = 0.25 * IN_CM

# Derived shape metrics. Both sides of a ratio carry the same unit, so each one
# reads the same whether the tape is imperial or metric, and a ratio survives a
# day when the scale is lying — it moves on shape, not on water or a full gut.
#
# `good` is the direction that counts as progress. Targets revised 2026-08-30 after checking what each number actually rests on.
# The milestone list is what makes a distant target usable: the next rung is
# reachable, the target is not, and a gauge that only shows the target reads as
# "no progress" for months.
#
#   shoulder_waist  ~1.6 is where cross-cultural attractiveness ratings peak,
#                   and the effect is NOT linear — past ~1.6 buys nothing. The
#                   familiar 1.618 is the golden ratio borrowed by fitness
#                   marketing; the study usually cited for it (Hughes & Gallup)
#                   measured shoulder-to-HIP, not shoulder-to-waist. Target set
#                   to 1.60 rather than dressing a round number as geometry.
#   waist_hip       The one with real evidence behind it. WHO puts men at or
#                   above 0.90 in abdominal obesity with materially raised
#                   metabolic risk, so 0.90 is a line to clear, not a goal, and
#                   0.85 is the rung past it.
#   chest_waist     Convention, not evidence. Steve Reeves' wrist-derived
#                   formula puts the waist at 70% of the chest, which is 1.43;
#                   his own 52/29 stage measurements were 1.79. 1.40 is the
#                   attainable end of that range.
#   waist_height    The best-evidenced ratio here and the only one that needs a
#                   number the tape cannot give. "Waist under half your height"
#                   — NICE-endorsed, and a meta-analysis of ~300k adults found
#                   it beats both waist circumference and BMI for cardiometabolic
#                   risk. Bands: under 0.5 healthy, 0.5-0.6 consider action.
#                   Height is exact, so only the waist contributes noise here.
#   shoulder_hip    No target either, but it earns a row for a specific reason:
#                   Hughes & Gallup, the study usually cited to justify 1.618
#                   for shoulder-to-waist, actually measured shoulder-to-HIP.
#                   This is the number that work was about, so it is tracked
#                   honestly rather than borrowed to prop up a different ratio.
#   shoulder_chest  Deliberately no target. Nothing published sets one, and
#                   inventing a number would be worse than admitting that. It
#                   still earns its row as a delt-versus-chest development read.
RATIOS = [
    {"key": "shoulder_waist", "label": "Shoulder : waist",
     "num": "shoulders", "den": "waist", "target": 1.60, "good": "up",
     "marks": [1.40, 1.50, 1.60]},
    {"key": "waist_height", "label": "Waist : height",
     "num": "waist", "den": "height", "target": 0.50, "good": "down",
     "marks": [0.55, 0.50, 0.45], "den_exact": True},
    {"key": "chest_waist", "label": "Chest : waist",
     "num": "chest", "den": "waist", "target": 1.40, "good": "up",
     "marks": [1.20, 1.30, 1.40]},
    {"key": "shoulder_chest", "label": "Shoulder : chest",
     "num": "shoulders", "den": "chest", "target": None, "good": "up",
     "marks": []},
    {"key": "shoulder_hip", "label": "Shoulder : hip",
     "num": "shoulders", "den": "hips", "target": None, "good": "up",
     "marks": []},
    {"key": "waist_hip", "label": "Waist : hip",
     "num": "waist", "den": "hips", "target": 0.90, "good": "down",
     "marks": [0.95, 0.90, 0.85]},
]

# Display order for the tape table: the V-taper measurements first, then the
# limbs. Anything with no readings is dropped rather than shown empty.
MEASURE_LABELS = [
    ("shoulders", "Shoulders"), ("chest", "Chest"), ("waist", "Waist"),
    ("hips", "Hips"), ("neck", "Neck"),
    ("bicepLeft", "Bicep L"), ("bicepRight", "Bicep R"),
    ("forearmLeft", "Forearm L"), ("forearmRight", "Forearm R"),
    ("thighLeft", "Thigh L"), ("thighRight", "Thigh R"),
    ("calfLeft", "Calf L"), ("calfRight", "Calf R"),
]

# Strength retention compares a recent window against the year before it.
WATCH_DAYS = 56
BASELINE_DAYS = 365
MIN_WATCH_DAYS = 3      # training days needed in each window to compare a lift


# --------------------------------------------------------------- ingest

def load_sessions(records):
    """Parsed records as session dicts, oldest first. Cardio is dropped."""
    out = []
    for rec in records:
        try:
            parsed = parse_record(rec["text"])
        except ParseError:
            continue
        try:
            dt = datetime.fromisoformat(parsed["date"].replace("Z", "+00:00"))
        except ValueError:
            continue
        exercises = [
            {"name": e["name"], "sets": e["sets"]}
            for e in parsed["exercises"]
            if e["sets"] and e["name"] not in CARDIO
        ]
        if not exercises:
            continue
        out.append({
            "dt": dt,
            "date": dt.date(),
            "local": dt + IST,
            "duration_s": parsed["duration_s"],
            "program": parsed["program"],
            "week": parsed["week"],
            "day_in_week": parsed["day_in_week"],
            "day_name": parsed["day_name"],
            "exercises": exercises,
        })
    out.sort(key=lambda s: s["dt"])
    return out


def all_sets(session):
    for ex in session["exercises"]:
        for s in ex["sets"]:
            yield ex["name"], s


def n_sets(session):
    return sum(len(ex["sets"]) for ex in session["exercises"])


def tonnage(session):
    return sum(s["reps"] * s["weight_kg"] for _, s in all_sets(session))


# --------------------------------------------------------------- sections

def monday(d):
    return d - timedelta(days=d.weekday())


def meta(sessions, active_now, exercises):
    reps = sum(s["reps"] for ses in sessions for _, s in all_sets(ses))
    sets = sum(n_sets(ses) for ses in sessions)
    secs = sum(ses["duration_s"] or 0 for ses in sessions)
    first, last = sessions[0]["date"], sessions[-1]["date"]
    return {
        "first_date": first.isoformat(),
        "last_date": last.isoformat(),
        "years": round((last - first).days / 365.25, 1),
        "sessions": len(sessions),
        "sets": sets,
        "reps": reps,
        "tonnage_kg": round(sum(tonnage(ses) for ses in sessions)),
        "hours": round(secs / 3600),
        "exercises": exercises,
        "active_now": active_now,
    }


def calendar_cells(sessions):
    """One cell per ISO week that holds at least one session."""
    cells = {}
    for ses in sessions:
        y, w, _ = ses["date"].isocalendar()
        key = (y, w)
        c = cells.setdefault(key, {"y": y, "w": w, "n": 0, "s": 0, "days": set()})
        c["n"] += 1
        c["s"] += n_sets(ses)
        c["days"].add(ses["date"])
    out = []
    for (y, w), c in sorted(cells.items()):
        monday = datetime.fromisocalendar(y, w, 1).date()
        out.append({"y": y, "w": w, "d": monday.isoformat(),
                    "n": c["n"], "s": c["s"]})
    return out


def layoffs(sessions, min_days=21):
    """Gaps longer than min_days between consecutive training days."""
    days = sorted({ses["date"] for ses in sessions})
    out = []
    for a, b in zip(days, days[1:]):
        gap = (b - a).days
        if gap > min_days:
            out.append({"from": a.isoformat(), "to": b.isoformat(), "days": gap})
    return out


def monthly(sessions):
    """Sessions and sets per calendar month, with a 12-month trailing average."""
    counts = defaultdict(lambda: {"sessions": 0, "sets": 0})
    for ses in sessions:
        key = ses["date"].strftime("%Y-%m")
        counts[key]["sessions"] += 1
        counts[key]["sets"] += n_sets(ses)

    first, last = sessions[0]["date"], sessions[-1]["date"]
    months = []
    y, m = first.year, first.month
    while (y, m) <= (last.year, last.month):
        months.append("%04d-%02d" % (y, m))
        m += 1
        if m == 13:
            y, m = y + 1, 1

    out = []
    for i, key in enumerate(months):
        window = months[max(0, i - 11):i + 1]
        avg = sum(counts[k]["sessions"] for k in window) / len(window)
        out.append({"m": key,
                    "sessions": counts[key]["sessions"],
                    "sets": counts[key]["sets"],
                    "avg12": round(avg, 1)})
    return out


def _median(values):
    v = sorted(values)
    if not v:
        return 0
    mid = len(v) // 2
    return v[mid] if len(v) % 2 else (v[mid - 1] + v[mid]) / 2


def yearly(sessions):
    by = defaultdict(list)
    for ses in sessions:
        by[ses["date"].year].append(ses)
    out = []
    for y in sorted(by):
        group = by[y]
        sets = sum(n_sets(s) for s in group)
        zero = sum(1 for s in group for _, st in all_sets(s) if st["weight_kg"] == 0)
        durations = [s["duration_s"] / 60 for s in group if s["duration_s"]]
        out.append({
            "y": y,
            "sessions": len(group),
            "sets": sets,
            "reps": sum(st["reps"] for s in group for _, st in all_sets(s)),
            "tonnage": round(sum(tonnage(s) for s in group)),
            "spy": round(sets / len(group), 1),
            "median_min": round(_median(durations)),
            "bw_share": round(100 * zero / sets, 1) if sets else 0.0,
        })
    return out


def category_shares(sessions, customs, builtins):
    """Percent of each year's sets that trained each reading category."""
    years = sorted({ses["date"].year for ses in sessions})
    counts = {c: defaultdict(int) for c in CATEGORIES}
    totals = defaultdict(int)
    unmapped = Counter()
    for ses in sessions:
        y = ses["date"].year
        for name, _set in all_sets(ses):
            cats = []
            for g in groups_for(name, customs, builtins):
                c = GROUP_TO_CATEGORY.get(g)
                if c and c not in cats:
                    cats.append(c)
            if not cats:
                unmapped[name] += 1
                continue
            for c in cats:
                counts[c][y] += 1
            totals[y] += len(cats)
    by_year = {}
    for c in CATEGORIES:
        by_year[c] = [round(100 * counts[c][y] / totals[y], 1) if totals[y] else 0.0
                      for y in years]
    raw = {c: [counts[c][y] for y in years] for c in CATEGORIES}
    return {"order": CATEGORIES, "years": years, "byYear": by_year, "raw": raw,
            "unmapped": sorted(unmapped)}


def rep_shares(sessions):
    years = sorted({ses["date"].year for ses in sessions})
    counts = {b[0]: defaultdict(int) for b in REP_BINS}
    totals = defaultdict(int)
    overall = Counter()
    for ses in sessions:
        y = ses["date"].year
        for _name, s in all_sets(ses):
            for label, lo, hi in REP_BINS:
                if lo <= s["reps"] <= hi:
                    counts[label][y] += 1
                    overall[label] += 1
                    totals[y] += 1
                    break
    total = sum(overall.values())
    return {
        "bins": [b[0] for b in REP_BINS],
        "years": years,
        "byYear": {b[0]: [round(100 * counts[b[0]][y] / totals[y], 1) if totals[y] else 0.0
                          for y in years] for b in REP_BINS},
        "overall": {b[0]: round(100 * overall[b[0]] / total, 1) if total else 0.0
                    for b in REP_BINS},
    }


def epley(weight_kg, reps):
    return weight_kg * (1 + reps / 30)


def is_free_weight(name):
    if any(w in name for w in MACHINE_WORDS):
        return False
    return True


def best_e1rm_by_day(sessions, machines=False):
    """name -> {date: best estimated 1RM that day}."""
    days = defaultdict(dict)
    for ses in sessions:
        for name, s in all_sets(ses):
            if not machines and not is_free_weight(name):
                continue
            if s["weight_kg"] <= 0 or s["reps"] > 15:
                continue
            v = epley(s["weight_kg"], s["reps"])
            cur = days[name].get(ses["date"])
            if cur is None or v > cur:
                days[name][ses["date"]] = v
    return days


def strength_watch(sessions, now, limit=8, names=None, machines=False):
    """Recent best estimated 1RM against the year before, per lift.

    This is the retention check for a cut: the recent window should hold its
    ground against the baseline, not fall away with the body weight.

    Machines are excluded by default, because a stack number does not carry
    between gyms. Pass machines=True when the comparison is a lift against its
    own past on the same equipment, where the stack is a fair yardstick.
    """
    days = best_e1rm_by_day(sessions, machines=machines)
    recent_from = now - timedelta(days=WATCH_DAYS)
    base_from = recent_from - timedelta(days=BASELINE_DAYS)
    out = []
    for name, by_day in days.items():
        if names is not None and name not in names:
            continue
        recent = [v for d, v in by_day.items() if d > recent_from]
        base = [v for d, v in by_day.items() if base_from < d <= recent_from]
        if len(recent) < MIN_WATCH_DAYS or len(base) < MIN_WATCH_DAYS:
            continue
        now_kg, base_kg = max(recent), max(base)
        out.append({
            "name": name,
            "now": round(now_kg, 1),
            "base": round(base_kg, 1),
            "delta_pct": round(100 * (now_kg / base_kg - 1), 1),
            "days": len(recent),
        })
    out.sort(key=lambda r: -r["delta_pct"])
    return out[:limit]


def _weekly_buckets(sessions, weeks, now):
    """Week-start dates for the last `weeks` weeks, and an index onto them."""
    starts = [monday(now) - timedelta(weeks=weeks - 1 - i) for i in range(weeks)]
    return starts, {w: i for i, w in enumerate(starts)}


def pattern_series(sessions, now, weeks=12):
    """Per movement pattern: weekly volume, plus each lift against its own past.

    Volume answers "is the stimulus still there"; e1RM answers "is the strength
    still there". A cut needs both, and for unloaded work only the first exists.
    """
    starts, idx = _weekly_buckets(sessions, weeks, now)
    out = []
    for spec in PATTERNS:
        names = set(spec["names"])
        sets = [0] * weeks
        reps = [0] * weeks
        tons = [0.0] * weeks
        best = [0] * weeks     # best unloaded set that week — the pull-up yardstick
        loaded = 0
        for ses in sessions:
            i = idx.get(monday(ses["date"]))
            for name, s in all_sets(ses):
                if name not in names:
                    continue
                if s["weight_kg"] > 0:
                    loaded += 1
                if i is None:
                    continue
                sets[i] += 1
                reps[i] += s["reps"]
                tons[i] += s["reps"] * s["weight_kg"]
                if s["weight_kg"] == 0 and s["reps"] > best[i]:
                    best[i] = s["reps"]
        best_reps = max(best)

        recent = sets[-2:] or [0]
        base = sets[:-2] or [0]
        out.append({
            "key": spec["key"],
            "label": spec["label"],
            "note": spec["note"],
            "weeks": [w.isoformat() for w in starts],
            "sets": sets,
            "reps": reps,
            "tonnage": [round(t) for t in tons],
            "sets_now": sets[-1],
            "sets_prev": sets[-2] if weeks > 1 else 0,
            "sets_mean": round(sum(base) / len(base), 1),
            "unloaded": loaded == 0,
            "best_reps": best,
            "best_unloaded_reps": best_reps,
            "lifts": strength_watch(sessions, now, limit=6,
                                    names=names, machines=True),
        })
    return out


def delt_heads(sessions, now, weeks=12):
    """Weekly sets per delt head, split into direct work and indirect stimulus."""
    starts, idx = _weekly_buckets(sessions, weeks, now)
    heads = []
    for spec in DELT_HEADS:
        direct = set(spec["direct"])
        indirect = set(spec["indirect"])
        d = [0] * weeks
        n = [0] * weeks
        for ses in sessions:
            i = idx.get(monday(ses["date"]))
            if i is None:
                continue
            for name, _s in all_sets(ses):
                if name in direct:
                    d[i] += 1
                elif name in indirect:
                    n[i] += 1
        heads.append({
            "key": spec["key"], "label": spec["label"],
            "direct": d, "indirect": n,
            "direct_now": d[-1], "indirect_now": n[-1],
            "direct_prev": d[-2] if weeks > 1 else 0,
        })
    return {"weeks": [w.isoformat() for w in starts], "heads": heads}


def e1rm_panels(sessions, limit=6, window=5, now=None, active_days=E1RM_ACTIVE_DAYS):
    """Best estimated 1RM per training day, for free-weight lifts still in use.

    Ranking by total training days alone surfaced lifts abandoned years ago —
    a panel for a press last touched in 2024 is history, not strength you are
    holding. A lift has to have been trained inside `active_days` to earn a
    panel; its whole history is still drawn once it does.
    """
    days = best_e1rm_by_day(sessions)
    if now is None:
        now = sessions[-1]["date"] if sessions else None
    if now is not None:
        cutoff = now - timedelta(days=active_days)
        days = {n: by_day for n, by_day in days.items() if max(by_day) >= cutoff}
    ranked = sorted(days.items(), key=lambda kv: -len(kv[1]))
    out = []
    for name, by_day in ranked:
        if len(by_day) < MIN_E1RM_DAYS:
            continue
        pts = [{"t": d.isoformat(), "v": round(v, 1)} for d, v in sorted(by_day.items())]
        roll = []
        for i in range(len(pts)):
            chunk = [p["v"] for p in pts[max(0, i - window + 1):i + 1]]
            roll.append({"t": pts[i]["t"], "v": round(_median(chunk), 1)})
        best = max(pts, key=lambda p: p["v"])
        out.append({"name": name, "points": pts, "roll": roll,
                    "best": best["v"], "best_date": best["t"]})
        if len(out) == limit:
            break
    return out


def bodyweight_moves(sessions):
    """Reps per year for movements that are almost always unloaded."""
    stats = defaultdict(lambda: {"sets": 0, "zero": 0})
    for ses in sessions:
        for name, s in all_sets(ses):
            st = stats[name]
            st["sets"] += 1
            if s["weight_kg"] == 0:
                st["zero"] += 1
    names = [n for n, st in stats.items()
             if st["sets"] >= 50 and st["zero"] / st["sets"] >= BW_SET_SHARE]

    years = sorted({ses["date"].year for ses in sessions})
    reps = {n: {y: 0 for y in years} for n in names}
    for ses in sessions:
        y = ses["date"].year
        for name, s in all_sets(ses):
            if name in reps and s["weight_kg"] == 0:
                reps[name][y] += s["reps"]
    order = sorted(names, key=lambda n: -sum(reps[n].values()))
    return {"order": order, "years": years,
            "reps": {n: [reps[n][y] for y in years] for n in order}}


def lifespans(sessions, customs, builtins):
    """First and last work set for every exercise with a real footprint."""
    info = {}
    for ses in sessions:
        for name, _s in all_sets(ses):
            d = ses["date"]
            rec = info.setdefault(name, {"first": d, "last": d, "sets": 0})
            rec["sets"] += 1
            if d < rec["first"]:
                rec["first"] = d
            if d > rec["last"]:
                rec["last"] = d
    out = []
    for name, rec in info.items():
        if rec["sets"] < MIN_LIFESPAN_SETS:
            continue
        gs = groups_for(name, customs, builtins)
        cat = GROUP_TO_CATEGORY.get(gs[0]) if gs else None
        out.append({"name": name, "first": rec["first"].isoformat(),
                    "last": rec["last"].isoformat(), "sets": rec["sets"],
                    "cat": cat or "Core", "group": gs[0] if gs else "Core"})
    # grouped by what the movement trains, then oldest first inside the group.
    # A flat first-seen list put the leg curl between two presses and made the
    # chart a chronology of the log rather than a picture of the programme.
    order = {g: i for i, g in enumerate(BROAD_GROUPS)}
    out.sort(key=lambda r: (order.get(r["group"], len(BROAD_GROUPS)),
                            r["first"], r["name"]))
    return out


def dow_matrix(sessions):
    """Sessions per weekday and local hour, Monday first."""
    m = [[0] * 24 for _ in range(7)]
    for ses in sessions:
        local = ses["local"]
        m[local.weekday()][local.hour] += 1
    return m


def weekly_volume(sessions, customs, builtins, weeks=26, now=None):
    """Sets and tonnage per broad group per week, most recent `weeks` weeks.

    A set counts once per group the exercise trains, never twice for two heads
    of the same group.
    """
    if now is None:
        now = sessions[-1]["date"]
    this_monday = monday(now)
    starts = [this_monday - timedelta(weeks=weeks - 1 - i) for i in range(weeks)]
    idx = {w: i for i, w in enumerate(starts)}

    sets = {g: [0.0] * weeks for g in BROAD_GROUPS}
    direct = {g: [0] * weeks for g in BROAD_GROUPS}
    indirect = {g: [0] * weeks for g in BROAD_GROUPS}
    tons = {g: [0.0] * weeks for g in BROAD_GROUPS}
    # A set with no external load carries no tonnage, so leaving it in the
    # denominator would make the ratio measure bodyweight share rather than
    # how heavy the loaded work was. Loaded sets are counted separately.
    loaded_sets = {g: [0.0] * weeks for g in BROAD_GROUPS}
    loaded_reps = {g: [0.0] * weeks for g in BROAD_GROUPS}
    days = [set() for _ in range(weeks)]
    performed = [0] * weeks          # sets actually done, before any group credit
    performed_loaded = [0] * weeks
    total_tons = [0.0] * weeks
    total_reps = [0] * weeks
    for ses in sessions:
        i = idx.get(monday(ses["date"]))
        if i is None:
            continue
        days[i].add(ses["date"])
        performed[i] += n_sets(ses)
        for name, s in all_sets(ses):
            work = s["reps"] * s["weight_kg"]
            if s["weight_kg"] > 0:
                performed_loaded[i] += 1
                total_tons[i] += work
                total_reps[i] += s["reps"]
            for g, credit in weighted_groups(name, customs, builtins).items():
                sets[g][i] += credit
                tons[g][i] += credit * work
                if s["weight_kg"] > 0:
                    loaded_sets[g][i] += credit
                    loaded_reps[g][i] += credit * s["reps"]
                if credit == 1.0:
                    direct[g][i] += 1
                else:
                    indirect[g][i] += 1

    def ratio(num, den):
        return [round(num[k] / den[k], 1) if den[k] else 0.0
                for k in range(weeks)]

    # On a Monday the current week is empty and every "this week" reading would
    # be a true but useless zero, so the page headlines the last week that holds
    # training and says which week that is.
    latest = len(starts) - 1
    while latest > 0 and performed[latest] == 0:
        latest -= 1
    current = len(starts) - 1

    return {
        "weeks": [w.isoformat() for w in starts],
        "latest": latest,          # last week holding work
        "current": current,        # the calendar week in progress
        "days_done": len(days[current]),
        "current_week_empty": performed[current] == 0,
        "sets": {g: [round(v, 1) for v in sets[g]] for g in BROAD_GROUPS},
        "direct": direct,
        "indirect": indirect,
        "tonnage": {g: [round(v) for v in tons[g]] for g in BROAD_GROUPS},
        "performed": performed,
        "sessions": [len(d) for d in days],
        # how heavy the work was, rather than how much of it there was
        "intensity": {
            "kg_per_set": ratio(total_tons, performed_loaded),
            "kg_per_rep": ratio(total_tons, total_reps),
            "loaded_sets": performed_loaded,
            "tonnage": [round(t) for t in total_tons],
            "reps": total_reps,
            "by_group": {g: ratio(tons[g], loaded_sets[g]) for g in BROAD_GROUPS},
            "per_rep_by_group": {g: ratio(tons[g], loaded_reps[g])
                                 for g in BROAD_GROUPS},
            "loaded_sets_by_group": {g: [round(v, 1) for v in loaded_sets[g]]
                                     for g in BROAD_GROUPS},
        },
    }


def muscle_week(sessions, customs, builtins, now=None, weeks=2):
    """Credited sets per individual muscle, for the last `weeks` weeks.

    The body figure is drawn per muscle head, so this stops at the muscle and
    never rolls up to a group: a lateral raise has to light the side deltoid
    alone. Credit is the same 1.0 target / 0.5 assist rule.
    """
    if now is None:
        now = sessions[-1]["date"]
    starts = [monday(now) - timedelta(weeks=weeks - 1 - i) for i in range(weeks)]
    idx = {w: i for i, w in enumerate(starts)}
    out = {}
    for ses in sessions:
        i = idx.get(monday(ses["date"]))
        if i is None:
            continue
        for name, _s in all_sets(ses):
            targets = muscles_for(name, customs, builtins)
            assists = [m for m in synergists_for(name, customs, builtins)
                       if m not in targets]
            for m, credit in ([(t, 1.0) for t in targets]
                              + [(a, SYNERGIST_CREDIT) for a in assists]):
                if m not in MUSCLE_TO_PARTS:
                    continue
                rec = out.setdefault(m, {"credit": [0.0] * weeks,
                                         "direct": [0] * weeks,
                                         "indirect": [0] * weeks})
                rec["credit"][i] += credit
                rec["direct" if credit == 1.0 else "indirect"][i] += 1
    for m, rec in out.items():
        rec["credit"] = [round(v, 1) for v in rec["credit"]]
        rec["parts"] = MUSCLE_TO_PARTS[m]
    return {"weeks": [w.isoformat() for w in starts], "muscles": out}


def mesocycle(sessions, customs, builtins):
    """The current block, by programme week rather than calendar week.

    A programme week rarely lines up with a calendar week — this block's week 1
    ran Wed to Mon — and the volume ramp is defined on the programme's weeks,
    so the block view has to count them its own way.
    """
    tagged = [s for s in sessions if s["program"] and s["week"]]
    if not tagged:
        return None
    program = tagged[-1]["program"]
    block = [s for s in tagged if s["program"] == program]
    weeks = {}
    for ses in block:
        w = weeks.setdefault(ses["week"], {
            "week": ses["week"], "days": [], "performed": 0,
            "sets": {g: 0.0 for g in BROAD_GROUPS},
            "direct": {g: 0 for g in BROAD_GROUPS},
        })
        w["days"].append({"d": ses["date"].isoformat(),
                          "day": ses["day_in_week"],
                          "name": ses["day_name"]})
        w["performed"] += n_sets(ses)
        for name, _s in all_sets(ses):
            for g, credit in weighted_groups(name, customs, builtins).items():
                w["sets"][g] += credit
                if credit == 1.0:
                    w["direct"][g] += 1
    out = []
    for n in sorted(weeks):
        w = weeks[n]
        w["sets"] = {g: round(v, 1) for g, v in w["sets"].items()}
        w["days"].sort(key=lambda d: d["d"])
        out.append(w)
    days_per_week = max((len(w["days"]) for w in out), default=0)

    # A block runs forward whether or not it has been logged yet. Once a week is
    # complete the next one is what you are about to train, so it belongs on the
    # chart as an empty column rather than appearing only after the first set.
    for w in out:
        w["status"] = ("complete" if len(w["days"]) >= days_per_week
                       else "in progress" if w["days"] else "not started")
    last = out[-1]
    if last["status"] == "complete":
        out.append({
            "week": last["week"] + 1, "days": [], "performed": 0,
            "sets": {g: 0.0 for g in BROAD_GROUPS},
            "direct": {g: 0 for g in BROAD_GROUPS},
            "status": "not started",
        })
    current = out[-1]
    return {
        "program": program,
        "started": block[0]["date"].isoformat(),
        "days_per_week": days_per_week,
        "current_week": current["week"],
        "current_day": len(current["days"]),
        "current_status": current["status"],
        "last_trained": block[-1]["date"].isoformat(),
        "weeks": out,
    }


def recent_sessions(sessions, customs, builtins, n=24):
    """The last n sessions: total sets, tonnage, and sets per group."""
    out = []
    for ses in sessions[-n:]:
        per = {g: 0.0 for g in BROAD_GROUPS}
        direct = {g: 0 for g in BROAD_GROUPS}
        for name, s in all_sets(ses):
            for g, credit in weighted_groups(name, customs, builtins).items():
                per[g] += credit
                if credit == 1.0:
                    direct[g] += 1
        out.append({
            "d": ses["date"].isoformat(),
            "sets": n_sets(ses),
            "tonnage": round(tonnage(ses)),
            "minutes": round((ses["duration_s"] or 0) / 60),
            "groups": {g: round(v, 1) for g, v in per.items() if v},
            "direct": {g: v for g, v in direct.items() if v},
        })
    return out


def smoothed_weight(series, window=SMOOTH_WINDOW_DAYS):
    """Gaussian-weighted estimate of current weight at the last reading.

    Weighted by distance in days rather than by position, so a gap between
    weigh-ins does not distort it. Only past readings exist at the last point,
    so this lags the raw number slightly — which is the point.
    """
    if not series:
        return None
    last = datetime.fromisoformat(series[-1]["d"]).date()
    sigma = window / 3.0
    num = den = 0.0
    for p in series:
        dt = (datetime.fromisoformat(p["d"]).date() - last).days
        if abs(dt) > window:
            continue
        w = math.exp(-0.5 * (dt / sigma) ** 2)
        num += w * p["kg"]
        den += w
    return round(num / den, 2) if den else None


def goal_block(series):
    """Where the body weight sits against the target band, and how far it has come."""
    goal = {"low": GOAL_LOW_KG, "high": GOAL_HIGH_KG}
    if not series:
        return goal
    latest = series[-1]
    smooth = smoothed_weight(series)
    goal["latest_kg"] = latest["kg"]          # the reading itself
    goal["latest_date"] = latest["d"]
    goal["smooth_kg"] = smooth                # the best estimate of where you are
    goal["smooth_window_days"] = SMOOTH_WINDOW_DAYS
    goal["to_goal_kg"] = round(smooth - GOAL_HIGH_KG, 1)
    goal["reached"] = smooth <= GOAL_HIGH_KG
    goal["in_band"] = goal["reached"]        # kept for older page builds

    # The start of the cut is the highest reading in the year before the latest one.
    year_ago = (datetime.fromisoformat(latest["d"]).date()
                - timedelta(days=365)).isoformat()
    window = [p for p in series if p["d"] >= year_ago] or series
    peak = max(window, key=lambda p: p["kg"])
    goal["peak_kg"] = peak["kg"]
    goal["peak_date"] = peak["d"]
    goal["lost_kg"] = round(peak["kg"] - smooth, 1)
    total = peak["kg"] - GOAL_HIGH_KG
    goal["progress_pct"] = round(100 * min(1.0, max(0.0, (peak["kg"] - smooth) / total)), 1) \
        if total > 0 else 100.0
    return goal


def milestones(series, goal):
    """Percentage-lost markers from the peak, plus the goal band as the last one.

    Fixed and evenly spaced, so each one arrives as its own event rather than
    moving with the data.
    """
    if not series or "peak_kg" not in goal:
        return []
    peak, peak_date = goal["peak_kg"], goal["peak_date"]
    after = [p for p in series if p["d"] >= peak_date]
    out = []
    for pct in MILESTONE_PCTS:
        kg = round(peak * (1 - pct / 100.0), 1)
        hit = next((p for p in after if p["kg"] <= kg), None)
        out.append({"pct": pct, "kg": kg, "label": "%g%% lost" % pct,
                    "hit": hit is not None,
                    "date": hit["d"] if hit else None,
                    "goal": False})
    goal_pct = round(100 * (peak - goal["high"]) / peak, 1)
    hit = next((p for p in after if p["kg"] <= goal["high"]), None)
    out.append({"pct": goal_pct, "kg": goal["high"], "label": "goal",
                "hit": hit is not None,
                "date": hit["d"] if hit else None,
                "goal": True})
    out.sort(key=lambda m: m["pct"])
    return out


def milestone_facts(ms, series):
    f = {}
    if not ms:
        return f
    done = [m for m in ms if m["hit"]]
    todo = [m for m in ms if not m["hit"]]
    f["milestones_hit"] = "%d of %d" % (len(done), len(ms))
    if done:
        f["last_milestone"] = done[-1]["label"]
        f["last_milestone_date"] = done[-1]["date"]
    if todo and series:
        nxt = todo[0]
        f["next_milestone"] = nxt["label"]
        f["next_milestone_kg"] = "%.1f kg" % nxt["kg"]
        f["to_next_milestone"] = "%.1f kg" % (series[-1]["kg"] - nxt["kg"])
    return f


def bodyweight_series(weights):
    """Body weight per day in kg, oldest first.

    A re-weigh minutes later replaces the reading rather than averaging with
    it; readings hours apart are separate measurements and do average.
    """
    by_day = daily_weights(weights.get("values", []))
    return [{"d": d.isoformat(), "kg": round(kg, 2)}
            for d, kg in sorted(by_day.items())]


def measure_series(values):
    """[(date, cm)] oldest first, one reading per day.

    The tape is read once per site. A second reading the same day is a redo of
    the first, so the later one wins outright rather than averaging into it.
    """
    by_day = {}
    for v in values or []:
        try:
            cm = parse_length(v["value"])
            dt = datetime.fromisoformat(str(v["date"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            continue
        by_day[dt.date()] = cm
    return [(d, by_day[d]) for d in sorted(by_day)]


def ratio_noise(num_cm, den_cm, noise_cm=TAPE_NOISE_CM, den_noise_cm=None):
    """How far a ratio can wander when the tape is off by one tick.

    A ratio inherits error from both sides: for a/b with each read good to
    ±noise, the worst case is noise/b + a·noise/b². Saying so is the
    difference between a signal and a story. A denominator that is not
    measured — height — contributes nothing, so it passes den_noise_cm=0.
    """
    if not den_cm:
        return None
    den_noise = noise_cm if den_noise_cm is None else den_noise_cm
    return noise_cm / den_cm + num_cm * den_noise / (den_cm ** 2)


def ratio_series(series, num, den):
    """[(date, ratio)] on every day both sites were measured."""
    a, b = dict(series.get(num) or []), dict(series.get(den) or [])
    return [(d, a[d] / b[d]) for d in sorted(set(a) & set(b)) if b[d]]


def ratios(series, noise_cm=TAPE_NOISE_CM):
    """Derived shape metrics, each with its own noise floor.

    The scale moves on water, food and salt; a ratio of two tape reads does
    not. That makes these the steadier read on shape even though each one is
    built from noisier parts, so every row carries the wobble it inherits and
    a change inside that band is reported flat rather than as movement.
    """
    out = []
    for spec in RATIOS:
        key, label = spec["key"], spec["label"]
        num, den = spec["num"], spec["den"]
        target, good, marks = spec["target"], spec["good"], spec["marks"]
        points = ratio_series(series, num, den)
        if not points:
            continue
        last_day, last_r = points[-1]
        floor = ratio_noise(dict(series[num])[last_day],
                            dict(series[den])[last_day], noise_cm,
                            0.0 if spec.get("den_exact") else None)
        row = {"key": key, "label": label, "good": good, "target": target,
               "latest": round(last_r, 3), "n": len(points),
               "noise": round(floor, 3) if floor else None,
               "d": last_day.isoformat(),
               "series": [{"d": d.isoformat(), "r": round(r, 3)}
                          for d, r in points]}
        if target is not None:
            row["to_target"] = round(target - last_r, 3)
        # the nearest rung not yet cleared, in this ratio's own direction
        ahead = [m for m in marks if (last_r < m if good == "up" else last_r > m)]
        if ahead:
            nxt = min(ahead) if good == "up" else max(ahead)
            row["next_mark"] = nxt
            row["to_next"] = round(abs(nxt - last_r), 3)
        row["marks"] = marks
        row["cleared"] = len(marks) - len(ahead)
        if len(points) > 1:
            first_day, first_r = points[0]
            change = last_r - first_r
            # which side moved the ratio. A ratio can improve entirely by the
            # denominator shrinking, which for a V-taper means getting smaller
            # rather than wider — the headline number cannot tell those apart,
            # so the two contributions are split out here.
            #   d(a/b) = da/b - a*db/b^2, to first order
            a_by, b_by = dict(series[num]), dict(series[den])
            a0, b0 = a_by[first_day], b_by[first_day]
            a1, b1 = a_by[last_day], b_by[last_day]
            if b0:
                from_num = (a1 - a0) / b0
                from_den = -a0 * (b1 - b0) / (b0 ** 2)
                row.update({
                    "num_site": num, "den_site": den,
                    "from_num": round(from_num, 5),
                    "from_den": round(from_den, 5),
                    # per unit, the denominator has exactly `ratio` times the
                    # leverage of the numerator: (a/b^2) / (1/b) = a/b
                    "lever_num": round(1.0 / b0, 5),
                    "lever_den": round(a0 / b0 ** 2, 5),
                })
            row.update({
                "change": round(change, 3),
                "from": first_day.isoformat(),
                "days": (last_day - first_day).days,
                "flat": floor is not None and abs(change) < floor,
                "improving": change > 0 if good == "up" else change < 0,
            })
        out.append(row)
    return out


def navy_bodyfat(waist_cm, neck_cm, height_cm=HEIGHT_CM):
    """US Navy tape estimate of body fat for men, as a percentage.

    Hodgdon & Beckett, Naval Health Research Center, 1984. The published form
    takes inches: 86.010·log10(waist − neck) − 70.041·log10(height) + 36.76.
    """
    if not (waist_cm and neck_cm and height_cm):
        return None
    gap_in = (waist_cm - neck_cm) / IN_CM
    if gap_in <= 0:
        return None
    return (86.010 * math.log10(gap_in)
            - 70.041 * math.log10(height_cm / IN_CM) + 36.76)


def composition(meas, smooth_kg, noise_cm=TAPE_NOISE_CM):
    """Fat and lean mass off the tape, and the muscle those imply.

    The Navy estimate is only good to about ±3-4 points against hydrostatic
    weighing, so the absolute number is soft and is labelled as such. Its
    error is systematic, though — same tape, same sites, same person — so the
    change between two readings is far tighter than the number itself. That
    is the whole reason it is worth carrying: it separates losing fat from
    losing weight, which the scale alone cannot do.

    FFMI is normalised to 1.83 m so it can be read against the usual scale,
    where the low twenties is a well-trained natural lifter.
    """
    series = {k: measure_series(v)
              for k, v in ((meas or {}).get("keys") or {}).items()}
    waist, neck = series.get("waist"), series.get("neck")
    if not waist or not neck:
        return None
    day = waist[-1][0]
    neck_by_day = dict(neck)
    if day not in neck_by_day:
        return None
    w_cm, n_cm = waist[-1][1], neck_by_day[day]
    bf = navy_bodyfat(w_cm, n_cm)
    if bf is None:
        return None

    # both sites move the estimate, and they move it in opposite directions
    hi = navy_bodyfat(w_cm + noise_cm, n_cm - noise_cm)
    lo = navy_bodyfat(w_cm - noise_cm, n_cm + noise_cm)
    noise = (hi - lo) / 2 if hi is not None and lo is not None else None

    out = {"bodyfat": round(bf, 1), "d": day.isoformat(),
           "noise": round(noise, 2) if noise else None,
           "height_cm": HEIGHT_CM, "accuracy": 3.5}
    if len(waist) > 1:
        prev_day, prev_w = waist[-2]
        if prev_day in neck_by_day:
            was = navy_bodyfat(prev_w, neck_by_day[prev_day])
            if was is not None:
                out["prev"] = round(was, 1)
                out["change"] = round(bf - was, 2)
                out["flat"] = noise is not None and abs(bf - was) < noise
                out["days"] = (day - prev_day).days
    if smooth_kg:
        lean = smooth_kg * (1 - bf / 100.0)
        h_m = HEIGHT_CM / 100.0
        out.update({
            "weight_kg": round(smooth_kg, 1),
            "fat_kg": round(smooth_kg - lean, 1),
            "lean_kg": round(lean, 1),
            "ffmi": round(lean / h_m ** 2 + 6.1 * (1.83 - h_m), 1),
        })
    return out


def measurements(meas, noise_cm=TAPE_NOISE_CM):
    """Latest tape readings and the change since the one before.

    Weekly readings are too few and too noisy to carry a rate, so nothing here
    is projected. Each row is the last value, the one before it, and the gap,
    with a change inside tape noise marked flat rather than called progress.
    Values are stored in cm and echoed in inches, the unit they are taken in.
    """
    series = {k: measure_series(v)
              for k, v in ((meas or {}).get("keys") or {}).items()}
    # a constant, carried on the waist's own dates so the pair always lines up
    if HEIGHT_CM and series.get("waist"):
        series["height"] = [(d, HEIGHT_CM) for d, _cm in series["waist"]]

    rows = []
    for key, label in MEASURE_LABELS:
        points = series.get(key)
        if not points:
            continue
        day, cm = points[-1]
        row = {"key": key, "label": label, "d": day.isoformat(),
               "cm": round(cm, 1), "in": round(cm / IN_CM, 2), "n": len(points)}
        if len(points) > 1:
            prev_day, prev_cm = points[-2]
            change = cm - prev_cm
            row.update({
                "prev_cm": round(prev_cm, 1),
                "prev_in": round(prev_cm / IN_CM, 2),
                "prev_d": prev_day.isoformat(),
                "change_cm": round(change, 1),
                "change_in": round(change / IN_CM, 2),
                "days": (day - prev_day).days,
                "flat": abs(change) < noise_cm,
            })
        rows.append(row)

    return {"rows": rows, "ratios": ratios(series, noise_cm),
            "noise_in": round(noise_cm / IN_CM, 2)}


# --------------------------------------------------------------- recovery

def _stdev(values):
    """Sample standard deviation; 0.0 when fewer than two points exist."""
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / n
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    return math.sqrt(var)


def _clamp(val, lo, hi):
    return max(lo, min(hi, val))


def _z_score_meta(z_good):
    """Map directional z-score (+ = better, - = worse) to transparent tier & 0-10 index.

    Linear, invertible mapping: score10 = clamp(6.0 + 2.0 * z, 0, 10)
      >= +1.0σ (8.0+)     : great
      +0.5..+1.0σ (7.0+)  : strong
      -0.5..+0.5σ (5-7)   : normal
      -1.0..-0.5σ (4-5)   : watch
      <= -1.0σ (<=4.0)    : strained
    """
    if z_good is None:
        return {
            "good_z": None,
            "score10": None,
            "tier": "calibrating",
            "tier_label": "Calibrating",
        }
    zc = round(_clamp(float(z_good), -3.0, 3.0), 2)
    s10 = round(_clamp(6.0 + 2.0 * zc, 0.0, 10.0), 1)
    if zc >= 1.0:
        tier, label = "great", "Great"
    elif zc >= 0.5:
        tier, label = "strong", "Strong"
    elif zc > -0.5:
        tier, label = "normal", "Normal"
    elif zc > -1.0:
        tier, label = "watch", "Watch"
    else:
        tier, label = "strained", "Strained"
    return {"good_z": zc, "score10": s10, "tier": tier, "tier_label": label}


def _rolling_metric(days_by_date, key, smooth_days=7, base_days=28, min_base=7,
                    ndigits=1):
    """Daily series with a 7d rolling mean and a strictly-prior 28d personal band.

    Today is excluded from its own baseline so a single acute shift cannot pull
    the reference band toward itself.
    """
    pts = []
    for d in sorted(days_by_date):
        val = days_by_date[d].get(key)
        if val is None or isinstance(val, bool):
            continue
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(fval):
            continue
        pts.append((d, fval))
    if not pts:
        return None

    series = []
    for i, (d, v) in enumerate(pts):
        s7_cut = d - timedelta(days=smooth_days - 1)
        s7_vals = [q for qd, q in pts[:i + 1] if qd >= s7_cut]
        s7 = sum(s7_vals) / len(s7_vals)

        base_cut = d - timedelta(days=base_days)
        base_vals = [q for qd, q in pts[:i] if base_cut <= qd < d]
        row = {"d": d.isoformat(), "v": round(v, ndigits), "s7": round(s7, ndigits)}
        if len(base_vals) >= min_base:
            med = _median(base_vals)
            sd = _stdev(base_vals)
            row["base_med"] = round(med, ndigits)
            row["base_sd"] = round(sd, max(ndigits, 2))
            row["band_low"] = round(med - sd, ndigits)
            row["band_high"] = round(med + sd, ndigits)
            if sd > 0:
                row["z"] = round((v - med) / sd, 2)
                row["s7_z"] = round((s7 - med) / sd, 2)
            else:
                row["z"] = 0.0
                row["s7_z"] = 0.0
        series.append(row)

    last = series[-1]
    ready = "base_med" in last
    return {
        "series": series[-60:],
        "all_by_date": {r["d"]: r for r in series},
        "latest": last,
        "s7": last["s7"],
        "base_med": last.get("base_med"),
        "base_sd": last.get("base_sd"),
        "band_low": last.get("band_low"),
        "band_high": last.get("band_high"),
        "z": last.get("z"),
        "s7_z": last.get("s7_z"),
        "baseline_ready": ready,
    }


def _strip_internal(metric):
    if not metric:
        return None
    return {k: v for k, v in metric.items() if k != "all_by_date"}


def _guardrail(days_by_date, key, label, unit, ndigits=2,
               abs_warn=None, abs_bad=None, low_warn=None, low_bad=None,
               low_only=False, direction="high", use_s7=False):
    m = _rolling_metric(days_by_date, key, ndigits=ndigits)
    if not m:
        return None
    last = m["latest"]
    v = last["v"]
    z = last.get("z")
    s7_z = m.get("s7_z")
    flag = "ok"
    use_low = low_only or low_bad is not None or low_warn is not None
    if (abs_bad is not None and abs(v) >= abs_bad) or \
       (low_bad is not None and v < low_bad) or \
       (z is not None and ((use_low and z <= -2.0) or
                           (not use_low and abs(z) >= 2.0))):
        flag = "bad"
    elif (abs_warn is not None and abs(v) >= abs_warn) or \
         (low_warn is not None and v < low_warn) or \
         (z is not None and ((use_low and z <= -1.5) or
                             (not use_low and abs(z) >= 1.5))):
        flag = "warn"

    raw_z = s7_z if use_s7 else z
    gz = None
    if raw_z is not None:
        if direction == "low":
            gz = -raw_z
        elif direction == "zero":
            gz = -abs(raw_z)
        else:
            gz = raw_z
    if flag == "bad":
        gz = min(gz, -1.5) if gz is not None else -1.5
    elif flag == "warn":
        gz = min(gz, -0.8) if gz is not None else -0.8
    if use_s7 and low_bad is not None and m["s7"] < low_bad:
        gz = min(gz, -1.5) if gz is not None else -1.5
    elif use_s7 and low_warn is not None and m["s7"] < low_warn:
        gz = min(gz, -0.6) if gz is not None else -0.6

    out = {
        "label": label,
        "unit": unit,
        "d": last["d"],
        "latest": v,
        "s7": m["s7"],
        "base_med": m["base_med"],
        "base_sd": m["base_sd"],
        "z": z,
        "s7_z": s7_z,
        "flag": flag,
        "series": [{"d": r["d"], "v": r["v"], "s7": r["s7"],
                    "z": r.get("z"), "s7_z": r.get("s7_z")}
                   for r in m["series"][-60:]],
    }
    out.update(_z_score_meta(gz))
    return out


def _hrv_ln_metrics(days_by_date, smooth_days=7, base_days=28, min_base=7):
    """Plews / Buchheit / Altini lnRMSSD + 7-day CV + SWC (±0.5 SD) framework.

    Log-transforming RMSSD normalizes right-skewed millisecond readings so
    symmetric SWC bands (±0.5 SD of prior 28d baseline) treat drops and jumps
    equally. Tracking 7-day CV alongside the 7-day rolling mean exposes
    autonomic volatility (acute load) and flattened CV + low mean (maladaptation).
    """
    pts = []
    for d in sorted(days_by_date):
        val = days_by_date[d].get("hrv_ms")
        if val is None or isinstance(val, bool):
            continue
        try:
            fval = float(val)
        except (TypeError, ValueError):
            continue
        if math.isfinite(fval) and fval > 0:
            pts.append((d, fval, math.log(fval)))
    if not pts:
        return None

    rows = []
    cv_history = []  # (date, cv7) for strictly-prior 28d CV baseline
    for i, (d, ms, lnv) in enumerate(pts):
        s7_cut = d - timedelta(days=smooth_days - 1)
        s7_ln = [q_ln for qd, _qms, q_ln in pts[:i + 1] if qd >= s7_cut]
        ln_s7 = sum(s7_ln) / len(s7_ln)
        cv7 = (round(100.0 * _stdev(s7_ln) / ln_s7, 2)
               if len(s7_ln) >= 4 and ln_s7 > 0 else None)

        base_cut = d - timedelta(days=base_days)
        base_ln = [q_ln for qd, _qms, q_ln in pts[:i] if base_cut <= qd < d]
        row = {
            "d": d.isoformat(),
            "ln_v": round(lnv, 3),
            "ln_s7": round(ln_s7, 3),
            "s7_geo_ms": round(math.exp(ln_s7), 1),
            "cv7": cv7,
        }
        if len(base_ln) >= min_base:
            b_mean = sum(base_ln) / len(base_ln)
            b_sd = _stdev(base_ln)
            swc = 0.5 * b_sd
            row["ln_base_mean"] = round(b_mean, 3)
            row["ln_base_sd"] = round(b_sd, 4)
            row["swc_low"] = round(b_mean - swc, 3)
            row["swc_high"] = round(b_mean + swc, 3)
            row["swc_low_ms"] = round(math.exp(b_mean - swc), 1)
            row["swc_high_ms"] = round(math.exp(b_mean + swc), 1)
            row["ln_z"] = round((lnv - b_mean) / b_sd, 2) if b_sd > 0 else 0.0
            row["ln_s7_z"] = round((ln_s7 - b_mean) / b_sd, 2) if b_sd > 0 else 0.0

        prior_cvs = [c for cd, c in cv_history if base_cut <= cd < d]
        if len(prior_cvs) >= min_base:
            cv_med = _median(prior_cvs)
            cv_sd = _stdev(prior_cvs)
            row["cv_base_med"] = round(cv_med, 2)
            row["cv_base_sd"] = round(cv_sd, 2)
            row["cv_swc_low"] = round(max(0.0, cv_med - 0.5 * cv_sd), 2)
            row["cv_swc_high"] = round(cv_med + 0.5 * cv_sd, 2)
            if cv7 is not None:
                raw_cv_z = -(cv7 - cv_med) / max(cv_sd, 0.25)
                if "swc_low" in row and row["ln_s7"] < row["swc_low"] and (
                    cv7 < row["cv_swc_low"] or (cv7 == 0.0 and cv_med > 0.0)
                ):
                    raw_cv_z = -abs(raw_cv_z)
                row["cv_good_z"] = round(_clamp(raw_cv_z, -3.0, 3.0), 2)
        if cv7 is not None:
            cv_history.append((d, cv7))
        rows.append(row)

    last = rows[-1]
    ready = "swc_low" in last
    cv_ready = ready and last.get("cv7") is not None and "cv_base_med" in last
    if not ready:
        mean_state = "calibrating"
        cv_state = "calibrating"
        quadrant = "calibrating"
    else:
        if last["ln_s7"] > last["swc_high"]:
            mean_state = "above"
        elif last["ln_s7"] < last["swc_low"]:
            mean_state = "below"
        else:
            mean_state = "within"

        if not cv_ready:
            cv_state = "calibrating"
        elif last["cv7"] > last["cv_swc_high"]:
            cv_state = "high"
        elif last["cv7"] < last["cv_swc_low"] or (last["cv7"] == 0.0 and last["cv_base_med"] > 0.0):
            cv_state = "low"
        else:
            cv_state = "normal"

        if mean_state == "below" and cv_state == "low":
            quadrant = "maladaptation"
        elif mean_state == "below" and cv_state == "high":
            quadrant = "overreaching"
        elif (mean_state == "within" and cv_state == "high") or \
             (mean_state == "below" and cv_state in ("normal", "calibrating")):
            quadrant = "acute-load"
        else:
            quadrant = "adapting"

    return {
        "by_date": {r["d"]: r for r in rows},
        "ln_s7": last["ln_s7"],
        "s7_geo_ms": last["s7_geo_ms"],
        "cv7": last.get("cv7"),
        "cv_base_med": last.get("cv_base_med"),
        "cv_base_sd": last.get("cv_base_sd"),
        "cv_swc_low": last.get("cv_swc_low"),
        "cv_swc_high": last.get("cv_swc_high"),
        "cv_good_z": last.get("cv_good_z"),
        "swc_low_ms": last.get("swc_low_ms"),
        "swc_high_ms": last.get("swc_high_ms"),
        "ln_z": last.get("ln_z"),
        "ln_s7_z": last.get("ln_s7_z"),
        "mean_state": mean_state,
        "cv_state": cv_state,
        "quadrant": quadrant,
    }


def sleep_regularity_index(days_by_date, window_days=14, epoch_min=5):
    """Phillips et al. (2017) / Windred et al. (2024) Sleep Regularity Index (0–100).

    Measures the probability of being in the same sleep/wake state at two points
    24 hours apart across consecutive logged days: SRI = -100 + 200 * match_rate.
    """
    slots_per_day = 1440 // epoch_min
    occupied = defaultdict(set)
    logged = set()
    for d, row in days_by_date.items():
        spans = row.get("sleep_asleep_spans")
        if not spans:
            continue
        logged.add(d)
        for pair in spans:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                continue
            s_min, e_min = int(pair[0]), int(pair[1])
            # Noon-to-noon 24h frame (+720 min) keeps overnight sleep spans
            # inside their wake-day without truncating the first/last night.
            for m in range(s_min, e_min, epoch_min):
                day_shift, rem = divmod(m + 720, 1440)
                occupied[d + timedelta(days=day_shift)].add(rem // epoch_min)

    if len(logged) < 2:
        return None
    sorted_logged = sorted(logged)
    pair_matches = {}
    for d in sorted_logged:
        nxt = d + timedelta(days=1)
        if nxt in logged:
            diff = len(occupied[d] ^ occupied[nxt])
            pair_matches[nxt] = slots_per_day - diff

    if len(pair_matches) < 5:
        return None

    series = []
    for end_d in sorted(pair_matches):
        cut = end_d - timedelta(days=window_days - 1)
        win = [m for pd, m in pair_matches.items() if cut <= pd <= end_d]
        if len(win) < 5:
            continue
        sri = round(-100.0 + 200.0 * sum(win) / (len(win) * slots_per_day), 1)
        series.append({"d": end_d.isoformat(), "sri": sri, "pairs": len(win)})

    if not series:
        return None
    return {
        "latest": series[-1]["sri"],
        "pairs": series[-1]["pairs"],
        "d": series[-1]["d"],
        "series": series[-45:],
    }


def recovery(fitbit, sessions, weight_series, weekly_vol, recent_sess):
    """Recovery, sleep, guardrails, NEAT, cardio, and load cross-checks from Fitbit Air.

    Returns None when no Fitbit data is available so pre-Fitbit builds keep
    working unchanged. Also enriches `recent_sess` entries in-place with
    session-day `rec` context when matched by IST date.
    """
    if not fitbit or not isinstance(fitbit, dict):
        return None
    raw_days = fitbit.get("days") or []
    days_by_date = {}
    for row in raw_days:
        iso = row.get("d")
        if not iso:
            continue
        try:
            d = datetime.fromisoformat(str(iso)[:10]).date()
        except ValueError:
            continue
        # Copy so derived keys (e.g. hr_dip_pct) never mutate caller's input
        r = dict(row)
        rhr_v = r.get("rhr_bpm")
        nrem_v = r.get("non_rem_hr_bpm")
        if rhr_v is not None and nrem_v is not None:
            try:
                rf, nf = float(rhr_v), float(nrem_v)
                if rf > 0 and nf > 0:
                    r["hr_dip_pct"] = round(100.0 * (rf - nf) / rf, 1)
            except (TypeError, ValueError):
                pass
        days_by_date[d] = r
    if not days_by_date:
        return None

    hrv = _rolling_metric(days_by_date, "hrv_ms", ndigits=1)
    hrv_ln = _hrv_ln_metrics(days_by_date)
    if hrv and hrv_ln:
        ln_by = hrv_ln["by_date"]
        for pt in hrv["series"]:
            extra = ln_by.get(pt["d"])
            if extra:
                pt.update({
                    "ln_v": extra["ln_v"],
                    "ln_s7": extra["ln_s7"],
                    "s7_geo_ms": extra["s7_geo_ms"],
                    "cv7": extra.get("cv7"),
                    "swc_low_ms": extra.get("swc_low_ms"),
                    "swc_high_ms": extra.get("swc_high_ms"),
                    "ln_z": extra.get("ln_z"),
                    "ln_s7_z": extra.get("ln_s7_z"),
                    "cv_good_z": extra.get("cv_good_z"),
                })
        cv_gz = hrv_ln.get("cv_good_z")
        if hrv_ln["quadrant"] == "maladaptation" and cv_gz is not None:
            cv_gz = -abs(cv_gz)
        hrv.update({
            "ln_s7": hrv_ln["ln_s7"],
            "s7_geo_ms": hrv_ln["s7_geo_ms"],
            "cv7": hrv_ln["cv7"],
            "cv_base_med": hrv_ln["cv_base_med"],
            "cv_base_sd": hrv_ln["cv_base_sd"],
            "cv_swc_low": hrv_ln["cv_swc_low"],
            "cv_swc_high": hrv_ln["cv_swc_high"],
            "cv_good_z": cv_gz,
            "cv_score": _z_score_meta(cv_gz),
            "swc_low_ms": hrv_ln["swc_low_ms"],
            "swc_high_ms": hrv_ln["swc_high_ms"],
            "ln_z": hrv_ln["ln_z"],
            "ln_s7_z": hrv_ln["ln_s7_z"],
            "mean_state": hrv_ln["mean_state"],
            "cv_state": hrv_ln["cv_state"],
            "quadrant": hrv_ln["quadrant"],
        })
        hrv_gz = hrv_ln["ln_s7_z"] if hrv_ln.get("ln_s7_z") is not None else hrv.get("s7_z")
        hrv.update(_z_score_meta(hrv_gz))
    elif hrv:
        hrv.update(_z_score_meta(hrv.get("s7_z")))

    rhr = _rolling_metric(days_by_date, "rhr_bpm", ndigits=1)
    if rhr:
        for pt in rhr["series"]:
            if pt.get("z") is not None:
                pt["good_z"] = round(_clamp(-pt["z"], -3.0, 3.0), 2)
            if pt.get("s7_z") is not None:
                pt["s7_good_z"] = round(_clamp(-pt["s7_z"], -3.0, 3.0), 2)
        rhr.update(_z_score_meta(-rhr["s7_z"] if rhr.get("s7_z") is not None else None))

    guardrails = {
        "temp": _guardrail(days_by_date, "skin_temp_delta_c", "Skin temp Δ", "°C",
                           ndigits=2, abs_warn=0.5, abs_bad=0.8, direction="zero", use_s7=False),
        "resp": _guardrail(days_by_date, "resp_rate", "Resp rate", "brpm",
                           ndigits=1, direction="low", use_s7=False),
        "spo2": _guardrail(days_by_date, "spo2_pct", "SpO2", "%",
                           ndigits=1, low_warn=95.0, low_bad=93.0, direction="high", use_s7=False),
    }

    # Measure 2: Autonomic depth (non-REM HR dip %, HRV Shannon entropy, deep-sleep RMSSD)
    deep_m = _rolling_metric(days_by_date, "hrv_deep_ms", ndigits=1)
    deep_block = None
    if deep_m:
        deep_block = _strip_internal(deep_m)
        if hrv:
            deep_block["vs_all_ms"] = round(deep_m["s7"] - hrv["s7"], 1)
    autonomic_depth = {
        "dip": _guardrail(days_by_date, "hr_dip_pct", "Non-REM HR dip", "%",
                          ndigits=1, low_warn=8.0, low_bad=5.0, low_only=True,
                          direction="high", use_s7=True),
        "entropy": _guardrail(days_by_date, "hrv_entropy", "HRV entropy", "bits",
                              ndigits=2, low_only=True, direction="high", use_s7=True),
        "deep_hrv": deep_block,
    }

    # Transparent autonomic summary — no black-box 0–100 score.
    hrv_ready = bool(hrv and hrv["baseline_ready"])
    rhr_ready = bool(rhr and rhr["baseline_ready"])
    hrv_low = hrv_ready and ((hrv["s7_z"] is not None and hrv["s7_z"] <= -0.8) or
                             (hrv["z"] is not None and hrv["z"] <= -1.2))
    rhr_high = rhr_ready and ((rhr["s7_z"] is not None and rhr["s7_z"] >= 0.8) or
                              (rhr["z"] is not None and rhr["z"] >= 1.2))
    g_flags = [g["flag"] for g in guardrails.values() if g]
    has_bad_guard = "bad" in g_flags
    has_warn_guard = "warn" in g_flags

    if not hrv_ready and not rhr_ready:
        status = "calibrating"
        reason = "fewer than 7 prior days for a personal 28d autonomic band"
    elif (hrv_low and rhr_high) or has_bad_guard:
        status = "watch"
    elif hrv_low or rhr_high or has_warn_guard:
        status = "strained"
    else:
        status = "steady"

    if status != "calibrating":
        parts = []
        if hrv and hrv["baseline_ready"]:
            q = hrv.get("quadrant")
            parts.append("HRV %.0f ms (%s)" % (hrv["s7"], q or "28d"))
        if rhr and rhr["baseline_ready"]:
            delta_rhr = rhr["s7"] - rhr["base_med"]
            parts.append("RHR %+.1f bpm vs baseline" % delta_rhr)
        flagged = [g["label"] for g in guardrails.values() if g and g["flag"] != "ok"]
        if flagged:
            parts.append("flagged: " + ", ".join(flagged))
        reason = " · ".join(parts) if parts else "within personal 28d band"

    q_now = hrv.get("quadrant") if hrv else "calibrating"
    if status == "calibrating":
        verdict = {
            "level": "calibrating",
            "title": "Building your baseline",
            "text": "Need at least 7 nights to establish your personal HRV and RHR ranges.",
        }
    elif status == "watch" or q_now == "maladaptation":
        flagged = [g["label"] for g in guardrails.values() if g and g["flag"] != "ok"]
        if flagged:
            v_txt = "Flagged overnight vitals (%s) alongside %s. Favor rest and sleep." % (", ".join(flagged), reason)
        else:
            v_txt = "Autonomic markers show sustained strain (%s). Favor a light day or extra rest." % reason
        verdict = {"level": "recover", "title": "Prioritize recovery", "text": v_txt}
    elif status == "strained" or q_now in ("overreaching", "acute-load"):
        v_txt = "Elevated autonomic strain (%s). Keep intensity controlled and watch recovery." % reason
        verdict = {"level": "easy", "title": "Manage training load", "text": v_txt}
    elif hrv and hrv.get("baseline_ready") and q_now == "adapting" and (
        hrv.get("swc_low_ms") is None or (hrv.get("s7_geo_ms") or hrv["s7"]) >= hrv["swc_low_ms"]
    ) and (not rhr or not rhr.get("baseline_ready") or rhr["s7"] <= rhr["base_med"] + 0.5):
        geo = hrv.get("s7_geo_ms") or hrv["s7"]
        cv_s = " with steady day-to-day rhythm (CV %.1f%%)" % hrv["cv7"] if hrv.get("cv7") is not None else ""
        rhr_s = (" and resting HR is %.1f bpm (%+.1f vs normal)" % (rhr["s7"], rhr["s7"] - rhr["base_med"])
                 if rhr and rhr.get("baseline_ready") else "")
        verdict = {
            "level": "push",
            "title": "Ready to push",
            "text": "HRV (%.1f ms) sits cleanly in your sweet spot%s%s. All overnight vitals look normal." % (
                geo, cv_s, rhr_s),
        }
    else:
        verdict = {
            "level": "steady",
            "title": "Steady baseline",
            "text": "Overnight HRV, resting HR, and vitals are inside your personal 28-day range.",
        }

    # Transparent composite recovery index: simple unweighted mean of available
    # core directional z-scores, safety-capped if a guardrail flags or HRV shows
    # maladaptation. Formula: score10 = clamp(6.0 + 2.0 * z, 0, 10).
    comp_candidates = [
        ("HRV", hrv.get("good_z") if hrv else None),
        ("RHR", rhr.get("good_z") if rhr else None),
        ("CV", hrv["cv_score"]["good_z"] if hrv and hrv.get("cv_score") else None),
        ("Dip", autonomic_depth["dip"].get("good_z") if autonomic_depth.get("dip") else None),
        ("Entropy", autonomic_depth["entropy"].get("good_z") if autonomic_depth.get("entropy") else None),
    ]
    comp_pairs = [(lbl, gz) for lbl, gz in comp_candidates if gz is not None]
    if comp_pairs:
        comp_z = sum(g for _lbl, g in comp_pairs) / len(comp_pairs)
        capped_by = None
        if has_bad_guard and comp_z > -1.2:
            comp_z = -1.2
            capped_by = "guardrail"
        elif q_now == "maladaptation" and comp_z > -1.0:
            comp_z = -1.0
            capped_by = "maladaptation"
        elif has_warn_guard and comp_z > -0.5:
            comp_z = -0.5
            capped_by = "guardrail"
        cmeta = _z_score_meta(comp_z)
        composite = {
            **cmeta,
            "score100": int(round(cmeta["score10"] * 10)),
            "n": len(comp_pairs),
            "components": [lbl for lbl, _g in comp_pairs],
            "capped_by": capped_by,
        }
    else:
        composite = {
            **_z_score_meta(None),
            "score100": None,
            "n": 0,
            "components": [],
            "capped_by": None,
        }

    summary = {
        "status": status,
        "reason": reason,
        "quadrant": q_now,
        "verdict": verdict,
        "composite": composite,
        "last_date": max(days_by_date).isoformat(),
        "day_count": len(days_by_date),
    }

    # Measure 3 & 4: Sleep architecture, SRI, awakenings, and nocturnal HR nadir timing
    sleep_m = _rolling_metric(days_by_date, "sleep_min", ndigits=0)
    sri_block = sleep_regularity_index(days_by_date)
    sleep_block = None
    if sleep_m:
        sleep_series = []
        for r in sleep_m["series"]:
            d_obj = datetime.fromisoformat(r["d"]).date()
            raw = days_by_date[d_obj]
            sleep_series.append({
                "d": r["d"],
                "total": int(round(r["v"])),
                "s7": int(round(r["s7"])),
                "deep": raw.get("sleep_deep_min"),
                "rem": raw.get("sleep_rem_min"),
                "light": raw.get("sleep_light_min"),
                "awake": raw.get("sleep_awake_min"),
                "awakenings": raw.get("sleep_awakenings"),
                "eff": raw.get("sleep_efficiency"),
                "start_ist": raw.get("sleep_start_ist"),
                "end_ist": raw.get("sleep_end_ist"),
                "mid_min": raw.get("sleep_mid_min"),
            })
        last7 = sleep_series[-7:]
        effs = [x["eff"] for x in last7 if x["eff"] is not None]
        awaks = [x["awakenings"] for x in last7 if x["awakenings"] is not None]
        deep_sh = [100.0 * x["deep"] / x["total"]
                   for x in last7 if x["deep"] is not None and x["total"] > 0]
        rem_sh = [100.0 * x["rem"] / x["total"]
                  for x in last7 if x["rem"] is not None and x["total"] > 0]
        mids_14 = [x["mid_min"] for x in sleep_series[-14:] if x["mid_min"] is not None]

        # Nocturnal HR nadir series (last 30 nights with nadir data)
        nadir_pts = []
        for d in sorted(days_by_date):
            raw = days_by_date[d]
            if raw.get("sleep_hr_nadir_pct") is None:
                continue
            nadir_pts.append({
                "d": d.isoformat(),
                "nadir_pct": round(float(raw["sleep_hr_nadir_pct"]), 1),
                "nadir_bpm": round(float(raw["sleep_hr_nadir_bpm"]), 1)
                if raw.get("sleep_hr_nadir_bpm") is not None else None,
                "first_bpm": raw.get("sleep_hr_first_half_bpm"),
                "second_bpm": raw.get("sleep_hr_second_half_bpm"),
                "curve": raw.get("sleep_hr_curve"),
            })
        nadir_block = None
        if nadir_pts:
            n_last7 = nadir_pts[-7:]
            n_last14 = nadir_pts[-14:]
            nbpms = [x["nadir_bpm"] for x in n_last7 if x["nadir_bpm"] is not None]
            curves = Counter(x["curve"] for x in n_last14 if x.get("curve"))
            nadir_block = {
                "series": nadir_pts[-30:],
                "latest": nadir_pts[-1],
                "nadir_pct_s7": round(sum(x["nadir_pct"] for x in n_last7) / len(n_last7), 1),
                "nadir_bpm_s7": round(sum(nbpms) / len(nbpms), 1) if nbpms else None,
                "early_share_14d": round(
                    100.0 * sum(1 for x in n_last14 if x["nadir_pct"] <= 55.0) / len(n_last14), 1
                ),
                "curve_counts_14d": dict(curves),
            }

        sleep_block = {
            "goal_min": SLEEP_GOAL_MIN,
            "series": sleep_series,
            "latest": sleep_series[-1],
            "s7_min": int(round(sleep_m["s7"])),
            "base_med_min": int(round(sleep_m["base_med"])) if sleep_m.get("base_med") is not None else None,
            "s7_z": sleep_m.get("s7_z"),
            **_z_score_meta(sleep_m.get("s7_z")),
            "eff_s7": round(sum(effs) / len(effs), 1) if effs else None,
            "awakenings_s7": round(sum(awaks) / len(awaks), 1) if awaks else None,
            "deep_pct_s7": round(sum(deep_sh) / len(deep_sh), 1) if deep_sh else None,
            "rem_pct_s7": round(sum(rem_sh) / len(rem_sh), 1) if rem_sh else None,
            "midpoint_sd_14d": round(_stdev(mids_14), 1) if len(mids_14) >= 2 else None,
            "sri": sri_block,
            "nadir": nadir_block,
        }

    # Measure 5: NEAT compensation, zone-split AZM, active minutes, kcal expenditure
    # Exclude today's incomplete cumulative rollups when fitbit.json was fetched before 22:00 IST
    # so half-day steps/kcal never drag down 7-day rolling averages or trigger false NEAT alerts.
    cum_days = days_by_date
    upd_raw = fitbit.get("updated_at")
    if isinstance(upd_raw, str) and upd_raw:
        try:
            upd_dt = datetime.fromisoformat(upd_raw.replace("Z", "+00:00"))
            if upd_dt.tzinfo is not None:
                upd_ist = upd_dt.astimezone(timezone(IST))
                if upd_ist.hour < 22:
                    partial_day = upd_ist.date()
                    filtered = {d: r for d, r in days_by_date.items() if d != partial_day}
                    if filtered:
                        cum_days = filtered
        except ValueError:
            pass

    steps_m = _rolling_metric(cum_days, "steps", ndigits=0)
    steps_block = None
    drift_pct = None
    if steps_m:
        all_step_vals = [r["v"] for r in steps_m["all_by_date"].values()]
        avg28 = round(sum(all_step_vals[-28:]) / len(all_step_vals[-28:])) if all_step_vals else None
        s7_steps = int(round(steps_m["s7"]))
        if avg28 and avg28 > 0:
            drift_pct = round(100.0 * (s7_steps - avg28) / avg28, 1)
        steps_block = {
            "series": [{"d": r["d"], "v": int(round(r["v"])), "s7": int(round(r["s7"]))}
                       for r in steps_m["series"]],
            "latest": int(round(steps_m["latest"]["v"])),
            "d": steps_m["latest"]["d"],
            "s7": s7_steps,
            "avg28": avg28,
            "base_med": int(round(steps_m["base_med"])) if steps_m.get("base_med") is not None else None,
            "s7_z": steps_m.get("s7_z"),
            **_z_score_meta(steps_m.get("s7_z")),
        }

    sorted_dates = sorted(days_by_date)
    last_d = sorted_dates[-1]
    cum_sorted = sorted(cum_days)
    cum_last_d = cum_sorted[-1]
    cum_cut_7d = cum_last_d - timedelta(days=6)
    azm_vals = [cum_days[d]["azm"] for d in cum_sorted
                if d >= cum_cut_7d and cum_days[d].get("azm") is not None]
    azm_7d = int(sum(azm_vals)) if azm_vals else None

    fb_vals = [cum_days[d]["azm_fat_burn"] for d in cum_sorted
               if d >= cum_cut_7d and cum_days[d].get("azm_fat_burn") is not None]
    cd_vals = [cum_days[d]["azm_cardio"] for d in cum_sorted
               if d >= cum_cut_7d and cum_days[d].get("azm_cardio") is not None]
    pk_vals = [cum_days[d]["azm_peak"] for d in cum_sorted
               if d >= cum_cut_7d and cum_days[d].get("azm_peak") is not None]
    azm_zones_7d = None
    if fb_vals or cd_vals or pk_vals:
        azm_zones_7d = {
            "fat_burn": int(sum(fb_vals)),
            "cardio": int(sum(cd_vals)),
            "peak": int(sum(pk_vals)),
        }

    def _waking_sedentary(raw):
        l_m = raw.get("active_light_min")
        m_m = raw.get("active_mod_min")
        v_m = raw.get("active_vig_min")
        if l_m is None and m_m is None and v_m is None:
            return None
        sl_m = raw.get("sleep_in_bed_min") or raw.get("sleep_min")
        if sl_m is None:
            return None
        active = (l_m or 0) + (m_m or 0) + (v_m or 0)
        return max(0, int(round(1440 - sl_m - active)))

    act_l = [cum_days[d]["active_light_min"] for d in cum_sorted
             if d >= cum_cut_7d and cum_days[d].get("active_light_min") is not None]
    act_m = [cum_days[d]["active_mod_min"] for d in cum_sorted
             if d >= cum_cut_7d and cum_days[d].get("active_mod_min") is not None]
    act_v = [cum_days[d]["active_vig_min"] for d in cum_sorted
             if d >= cum_cut_7d and cum_days[d].get("active_vig_min") is not None]
    sed_w = [_waking_sedentary(cum_days[d]) for d in cum_sorted if d >= cum_cut_7d]
    sed_w = [x for x in sed_w if x is not None]
    active_min_7d = None
    if act_l or act_m or act_v:
        active_min_7d = {
            "light": round(sum(act_l) / len(act_l)) if act_l else 0,
            "moderate": round(sum(act_m) / len(act_m)) if act_m else 0,
            "vigorous": round(sum(act_v) / len(act_v)) if act_v else 0,
            "sedentary_waking": round(sum(sed_w) / len(sed_w)) if sed_w else None,
        }

    kcal_m = _rolling_metric(cum_days, "total_kcal", ndigits=0)
    kcal_block = None
    if kcal_m:
        all_kc = [r["v"] for r in kcal_m["all_by_date"].values()]
        kc28 = round(sum(all_kc[-28:]) / len(all_kc[-28:])) if all_kc else None
        kc7 = int(round(kcal_m["s7"]))
        kcal_block = {
            "s7": kc7,
            "avg28": kc28,
            "drift": kc7 - kc28 if kc28 is not None else None,
        }

    vo2_pts = [(d, float(days_by_date[d]["vo2_max"])) for d in sorted_dates
               if days_by_date[d].get("vo2_max") is not None]
    vo2_block = None
    if vo2_pts:
        vd, vv = vo2_pts[-1]
        prior = [v for d, v in vo2_pts[:-1] if d <= vd - timedelta(days=21)]
        vo2_block = {
            "latest": round(vv, 1),
            "d": vd.isoformat(),
            "delta_28d": round(vv - prior[-1], 1) if prior else None,
        }

    # Weekly NEAT aligned with weekly bodyweight change (last 12 Monday weeks)
    wt_by_wk = defaultdict(list)
    for p in weight_series or []:
        try:
            wd = datetime.fromisoformat(p["d"]).date()
        except (KeyError, ValueError):
            continue
        wt_by_wk[monday(wd)].append(p["kg"])
    wt_mean = {w: sum(vs) / len(vs) for w, vs in wt_by_wk.items() if vs}

    fb_by_wk = defaultdict(list)
    for d, row in days_by_date.items():
        fb_by_wk[monday(d)].append(row)
    cum_by_wk = defaultdict(list)
    for d, row in cum_days.items():
        cum_by_wk[monday(d)].append(row)

    anchor_mon = monday(last_d)
    neat_weeks = [anchor_mon - timedelta(weeks=11 - i) for i in range(12)]
    weekly_neat = []
    for wk in neat_weeks:
        rows = fb_by_wk.get(wk) or []
        cum_rows = cum_by_wk.get(wk) or []
        prev_wk = wk - timedelta(weeks=1)
        rate = (round(wt_mean[wk] - wt_mean[prev_wk], 2)
                if wk in wt_mean and prev_wk in wt_mean else None)
        st_vals = [r["steps"] for r in cum_rows if r.get("steps") is not None]
        az_vals = [r["azm"] for r in cum_rows if r.get("azm") is not None]
        sl_vals = [r["sleep_min"] for r in rows if r.get("sleep_min") is not None]
        kc_vals = [r["total_kcal"] for r in cum_rows if r.get("total_kcal") is not None]
        lt_vals = [r["active_light_min"] for r in cum_rows if r.get("active_light_min") is not None]
        mv_vals = [(r.get("active_mod_min") or 0) + (r.get("active_vig_min") or 0)
                   for r in cum_rows
                   if r.get("active_mod_min") is not None or r.get("active_vig_min") is not None]
        sd_vals = [x for x in (_waking_sedentary(r) for r in cum_rows) if x is not None]
        fb_wk = [r["azm_fat_burn"] for r in cum_rows if r.get("azm_fat_burn") is not None]
        cp_wk = [(r.get("azm_cardio") or 0) + (r.get("azm_peak") or 0)
                 for r in cum_rows if r.get("azm_cardio") is not None or r.get("azm_peak") is not None]
        weekly_neat.append({
            "w": wk.isoformat(),
            "weight_rate_kg": rate,
            "steps_avg": round(sum(st_vals) / len(st_vals)) if st_vals else None,
            "azm_sum": int(sum(az_vals)) if az_vals else None,
            "sleep_avg_min": round(sum(sl_vals) / len(sl_vals)) if sl_vals else None,
            "kcal_avg": round(sum(kc_vals) / len(kc_vals)) if kc_vals else None,
            "light_avg": round(sum(lt_vals) / len(lt_vals)) if lt_vals else None,
            "mod_vig_avg": round(sum(mv_vals) / len(mv_vals)) if mv_vals else None,
            "sedentary_avg": round(sum(sd_vals) / len(sd_vals)) if sd_vals else None,
            "azm_fat_burn_sum": int(sum(fb_wk)) if fb_wk else None,
            "azm_cardio_peak_sum": int(sum(cp_wk)) if cp_wk else None,
        })

    # Weekly systemic load vs. autonomic response (last 12 weeks from weekly_vol)
    hrv_by_iso = hrv["all_by_date"] if hrv else {}
    rhr_by_iso = rhr["all_by_date"] if rhr else {}
    weekly_load = []
    if weekly_vol and weekly_vol.get("weeks"):
        anchor_i = weekly_vol.get("current", len(weekly_vol["weeks"]) - 1)
        start_i = max(0, anchor_i - 11)
        vol_ton = (weekly_vol.get("intensity") or {}).get("tonnage") or []
        for idx in range(start_i, anchor_i + 1):
            wk_iso = weekly_vol["weeks"][idx]
            wk_d = datetime.fromisoformat(wk_iso).date()
            rows = fb_by_wk.get(wk_d) or []
            wk_isos = [(wk_d + timedelta(days=k)).isoformat() for k in range(7)]
            h_vals = [hrv_by_iso[x]["v"] for x in wk_isos if x in hrv_by_iso]
            hz_vals = [hrv_by_iso[x]["z"] for x in wk_isos
                       if x in hrv_by_iso and hrv_by_iso[x].get("z") is not None]
            r_vals = [rhr_by_iso[x]["v"] for x in wk_isos if x in rhr_by_iso]
            rz_vals = [rhr_by_iso[x]["z"] for x in wk_isos
                       if x in rhr_by_iso and rhr_by_iso[x].get("z") is not None]
            sl_vals = [r["sleep_min"] for r in rows if r.get("sleep_min") is not None]
            weekly_load.append({
                "w": wk_iso,
                "sets": weekly_vol["performed"][idx],
                "tonnage_kg": vol_ton[idx] if idx < len(vol_ton) else 0,
                "hrv_avg": round(sum(h_vals) / len(h_vals), 1) if h_vals else None,
                "rhr_avg": round(sum(r_vals) / len(r_vals), 1) if r_vals else None,
                "sleep_avg_min": round(sum(sl_vals) / len(sl_vals)) if sl_vals else None,
                "hrv_z_avg": round(sum(hz_vals) / len(hz_vals), 2) if hz_vals else None,
                "rhr_z_avg": round(sum(rz_vals) / len(rz_vals), 2) if rz_vals else None,
            })

    # Measure 6: Lifting-session cardiovascular cost & incline-walk finisher summaries
    strength_ex = []
    finisher_ex = []
    strength_by_day = {}
    finisher_by_day = {}
    for d in sorted_dates:
        iso = d.isoformat()
        exs = days_by_date[d].get("exercises") or []
        st_cands = [e for e in exs if e.get("type") == "STRENGTH_TRAINING" and e.get("avg_hr") is not None]
        if st_cands:
            best_st = max(st_cands, key=lambda e: (e.get("duration_min") or 0))
            rec_st = {
                "d": iso,
                "avg_hr": best_st["avg_hr"],
                "azm": best_st.get("azm"),
                "kcal": best_st.get("kcal"),
                "duration_min": best_st.get("duration_min"),
            }
            strength_ex.append(rec_st)
            strength_by_day[d] = rec_st

        fin_cands = [
            e for e in exs
            if e.get("type") == "INCLINE_WALK"
            or (e.get("type") in ("WALK", "WALKING", "TREADMILL") and (e.get("duration_min") or 0) >= 10)
        ]
        if fin_cands:
            best_fin = max(
                fin_cands,
                key=lambda e: (1 if e.get("type") == "INCLINE_WALK" else 0,
                               1 if e.get("avg_hr") is not None else 0,
                               e.get("duration_min") or 0),
            )
            dur = best_fin.get("duration_min") or 0
            dist = best_fin.get("distance_km")
            hr_v = best_fin.get("avg_hr")
            hr_per_kmh = None
            if hr_v and dist and dur > 0:
                kmh = dist / (dur / 60.0)
                if kmh > 0.5:
                    hr_per_kmh = round(hr_v / kmh, 1)
            rec_fin = {
                "d": iso,
                "type": best_fin.get("type"),
                "avg_hr": hr_v,
                "duration_min": dur,
                "distance_km": dist,
                "azm": best_fin.get("azm"),
                "hr_per_kmh": hr_per_kmh,
            }
            finisher_ex.append(rec_fin)
            finisher_by_day[d] = rec_fin

    cardio_block = None
    if strength_ex or finisher_ex:
        cut_28 = (last_d - timedelta(days=27)).isoformat()
        st_recent = strength_ex[-20:]
        fin_recent = finisher_ex[-20:]
        fin_hrs = [x["avg_hr"] for x in fin_recent if x.get("avg_hr") is not None]
        fin_kms = [x["distance_km"] for x in fin_recent if x.get("distance_km") is not None]
        fin_mins = [x["duration_min"] for x in fin_recent if x.get("duration_min")]
        cardio_block = {
            "strength": {
                "series": st_recent,
                "mean_hr": round(sum(x["avg_hr"] for x in st_recent) / len(st_recent), 1) if st_recent else None,
                "count_28d": sum(1 for x in strength_ex if x["d"] >= cut_28),
            },
            "finishers": {
                "series": fin_recent,
                "count_28d": sum(1 for x in finisher_ex if x["d"] >= cut_28),
                "mean_hr": round(sum(fin_hrs) / len(fin_hrs), 1) if fin_hrs else None,
                "mean_km": round(sum(fin_kms) / len(fin_kms), 2) if fin_kms else None,
                "mean_min": round(sum(fin_mins) / len(fin_mins), 1) if fin_mins else None,
            },
        }

    # Enrich recent sessions with prior-night sleep, morning HRV/RHR, and Fitbit session cardio
    for ses in recent_sess or []:
        iso = ses.get("d")
        if not iso:
            continue
        try:
            sd = datetime.fromisoformat(iso).date()
        except ValueError:
            continue
        raw = days_by_date.get(sd)
        if not raw:
            continue
        rec = {}
        if raw.get("sleep_min") is not None:
            rec["sleep_min"] = int(raw["sleep_min"])
        if raw.get("hrv_ms") is not None:
            rec["hrv_ms"] = round(float(raw["hrv_ms"]), 1)
            if iso in hrv_by_iso and hrv_by_iso[iso].get("z") is not None:
                rec["hrv_z"] = hrv_by_iso[iso]["z"]
        if raw.get("rhr_bpm") is not None:
            rec["rhr_bpm"] = int(round(float(raw["rhr_bpm"])))
        if sd in strength_by_day:
            st_d = strength_by_day[sd]
            rec["session_hr"] = st_d["avg_hr"]
            if st_d.get("azm") is not None:
                rec["session_azm"] = st_d["azm"]
            if st_d.get("kcal") is not None:
                rec["session_kcal"] = st_d["kcal"]
        if sd in finisher_by_day:
            fn_d = finisher_by_day[sd]
            if fn_d.get("avg_hr") is not None:
                rec["finisher_hr"] = fn_d["avg_hr"]
            if fn_d.get("duration_min"):
                rec["finisher_min"] = fn_d["duration_min"]
            if fn_d.get("distance_km") is not None:
                rec["finisher_km"] = fn_d["distance_km"]
        if rec:
            ses["rec"] = rec

    # Sleep-stratified session output (< 8h vs >= 8h), only when both buckets hold >= 3 sessions
    short_s, full_s = [], []
    for ses in sessions or []:
        raw = days_by_date.get(ses["date"])
        if not raw or raw.get("sleep_min") is None:
            continue
        pair = (n_sets(ses), tonnage(ses))
        (short_s if raw["sleep_min"] < SLEEP_GOAL_MIN else full_s).append(pair)
    sleep_split = None
    if len(short_s) >= 3 and len(full_s) >= 3:
        sleep_split = {
            "threshold_min": SLEEP_GOAL_MIN,
            "under": {
                "sessions": len(short_s),
                "sets_mean": round(sum(x[0] for x in short_s) / len(short_s), 1),
                "tonnage_mean": round(sum(x[1] for x in short_s) / len(short_s)),
            },
            "at_or_over": {
                "sessions": len(full_s),
                "sets_mean": round(sum(x[0] for x in full_s) / len(full_s), 1),
                "tonnage_mean": round(sum(x[1] for x in full_s) / len(full_s)),
            },
        }

    return {
        "summary": summary,
        "hrv": _strip_internal(hrv),
        "rhr": _strip_internal(rhr),
        "autonomic_depth": autonomic_depth,
        "sleep": sleep_block,
        "guardrails": guardrails,
        "neat": {
            "steps": steps_block,
            "drift_pct": drift_pct,
            "azm_7d": azm_7d,
            "azm_zones_7d": azm_zones_7d,
            "active_min_7d": active_min_7d,
            "kcal": kcal_block,
            "vo2_max": vo2_block,
            "weekly_neat": weekly_neat,
        },
        "cardio": cardio_block,
        "weekly_load": weekly_load,
        "sleep_split": sleep_split,
    }


# ------------------------------------------------------- regime & momentum

def _ols_slope_per_week(pts):
    """Ordinary least-squares slope in kg/week over [(date, kg)] points."""
    if len(pts) < 2:
        return None
    d0 = pts[0][0]
    xs = [(d - d0).days for d, _ in pts]
    ys = [kg for _, kg in pts]
    if xs[-1] - xs[0] <= 0:
        return None
    n = len(xs)
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return (sxy / sxx) * 7.0


def detect_regime(weight_series, goal=None, now=None):
    """Classify current bodyweight regime ('cut', 'maintain', 'gain') from recent trend.

    Uses a 28-day OLS linear slope (widening to 42d if weigh-ins are sparse).
    When no recent weigh-ins exist up to `now` (cron update date), the latest
    logged weight is carried forward daily through `now` so long gaps naturally
    reflect maintenance until a new scale reading arrives. Deadband: ±0.15 kg/wk.
    """
    if not weight_series or len(weight_series) < 2:
        return None
    pts = []
    for p in weight_series:
        try:
            d = datetime.fromisoformat(str(p["d"])[:10]).date()
            kg = float(p["kg"])
        except (KeyError, TypeError, ValueError):
            continue
        pts.append((d, kg))
    if len(pts) < 2:
        return None
    pts.sort(key=lambda x: x[0])

    last_d, last_kg = pts[-1]
    ref_date = now if now is not None else last_d
    carried_days = max(0, (ref_date - last_d).days)
    carried_forward = carried_days > 0
    stale = carried_days > 14

    eff_pts = list(pts)
    if carried_days > 0:
        for k in range(1, carried_days + 1):
            eff_pts.append((last_d + timedelta(days=k), last_kg))

    win_cut = ref_date - timedelta(days=27)
    real_readings_28d = sum(1 for d, _ in pts if d >= win_cut)
    win = [(d, kg) for d, kg in eff_pts if d >= win_cut]
    if len(win) < 4 or (win[-1][0] - win[0][0]).days < 10:
        win = [(d, kg) for d, kg in eff_pts if d >= ref_date - timedelta(days=41)]

    n_readings = len(win)
    span_days = (win[-1][0] - win[0][0]).days if n_readings >= 2 else 0
    rate_28d = _ols_slope_per_week(win)
    anchor_kg = sum(kg for _, kg in win) / n_readings
    smooth_kg = (goal or {}).get("smooth_kg") or smoothed_weight(weight_series) or last_kg
    if carried_days >= 14:
        smooth_kg = last_kg
    first_chunk = [kg for _, kg in win[:min(3, n_readings)]]
    delta_28d = smooth_kg - (sum(first_chunk) / len(first_chunk))

    win14 = [(d, kg) for d, kg in eff_pts if d >= ref_date - timedelta(days=13)]
    rate_14d = (_ols_slope_per_week(win14)
                if len(win14) >= 4 and (win14[-1][0] - win14[0][0]).days >= 8
                else None)

    if n_readings < 3 or span_days < 7 or rate_28d is None:
        rate_val = rate_28d or 0.0
        mode, label = "maintain", "Maintain"
        band_low, band_high, target = -0.15, 0.15, 0.0
        pace_status = "calibrating"
        confidence = "low"
        provisional = True
    else:
        rate_val = rate_28d
        if rate_val <= -0.15:
            mode, label = "cut", "Cut"
            band_low, band_high, target = -0.70, -0.25, -0.45
            pace_status = ("on-track" if -0.70 <= rate_val <= -0.25
                           else "aggressive" if rate_val < -0.70 else "slow")
        elif rate_val >= 0.15:
            mode, label = "gain", "Gain"
            band_low, band_high, target = 0.15, 0.35, 0.25
            pace_status = ("on-track" if 0.15 <= rate_val <= 0.35
                           else "aggressive" if rate_val > 0.35 else "slow")
        else:
            mode, label = "maintain", "Maintain"
            band_low, band_high, target = -0.15, 0.15, 0.0
            pace_status = "stable"

        if carried_days >= 14 and mode == "maintain":
            confidence = "assumed"
            provisional = False
        else:
            same_sign = rate_14d is None or (rate_14d * rate_val) > 0
            real_span = (pts[-1][0] - pts[0][0]).days
            if span_days >= 21 and (real_readings_28d >= 10 or (carried_days == 0 and n_readings >= 10)) and (
                (mode in ("cut", "gain") and abs(rate_val) >= 0.20 and same_sign)
                or (mode == "maintain" and abs(rate_val) <= 0.10)
            ):
                confidence = "high"
            elif span_days >= 14 and (real_readings_28d >= 6 or (real_span >= 14 and n_readings >= 6)):
                confidence = "moderate"
            else:
                confidence = "low"
            provisional = confidence == "low"

    pct_wk = round(100.0 * rate_val / smooth_kg, 2) if smooth_kg else None
    drift = round(smooth_kg - anchor_kg, 2) if smooth_kg else None
    if confidence == "assumed":
        summary = "Maintaining near %.1f kg (held from %d %s — assumed flat until next weigh-in)" % (
            last_kg, last_d.day, MONTH_NAMES[last_d.month - 1])
    elif pace_status == "calibrating":
        summary = "Calibrating regime (%d weigh-ins over %dd)" % (n_readings, span_days)
    elif mode == "cut":
        summary = "Losing %.2f kg/wk (%+.2f%% BW/wk) over %dd — %s" % (
            abs(rate_val), pct_wk or 0.0, span_days, pace_status.replace("-", " "))
    elif mode == "gain":
        summary = "Gaining %.2f kg/wk (%+.2f%% BW/wk) over %dd — %s" % (
            rate_val, pct_wk or 0.0, span_days, pace_status.replace("-", " "))
    else:
        summary = "Holding near %.1f kg (%+.2f kg/wk over %dd) — %s" % (
            anchor_kg, rate_val, span_days, pace_status)

    return {
        "mode": mode,
        "label": label,
        "confidence": confidence,
        "provisional": provisional,
        "as_of": ref_date.isoformat(),
        "last_date": last_d.isoformat(),
        "carried_forward": carried_forward,
        "carried_days": carried_days,
        "real_readings_28d": real_readings_28d,
        "stale": stale,
        "stale_days": carried_days,
        "rate_kg_wk": round(rate_val, 2),
        "rate_pct_wk": pct_wk,
        "rate_14d_kg_wk": round(rate_14d, 2) if rate_14d is not None else None,
        "window_days": span_days,
        "readings": n_readings,
        "anchor_kg": round(anchor_kg, 2),
        "drift_from_anchor_kg": drift,
        "delta_28d_kg": round(delta_28d, 2),
        "band_low_kg_wk": band_low,
        "band_high_kg_wk": band_high,
        "target_kg_wk": target,
        "pace_status": pace_status,
        "summary": summary,
    }


def momentum_highlights(regime, goal, meas, comp, vol, watch, patterns, block, rec, now=None):
    """Extract noise-floor-validated positive trends ('wins') and watch cues ('attention').

    Every win requires a real shift past the domain's noise floor or personal
    28-day baseline — never single-day water wobble or sub-noise tape wiggle.
    """
    mode = (regime or {}).get("mode", "maintain")
    candidates = []
    attention = []

    def _stale_tape_meta(iso_str):
        if now is None or not iso_str:
            return 0, ""
        try:
            d = datetime.fromisoformat(str(iso_str)[:10]).date()
        except ValueError:
            return 0, ""
        age = max(0, (now - d).days)
        if age > 35:
            return 25, " · as of %d %s" % (d.day, MONTH_NAMES[d.month - 1])
        return 0, ""

    def add_win(wid, domain, tag, title, metric, detail, score):
        candidates.append({
            "id": wid,
            "domain": domain,
            "tag": tag,
            "title": title,
            "metric": metric,
            "detail": detail,
            "score": score,
        })

    def add_attn(severity, domain, tag, title, metric, detail):
        attention.append({
            "severity": severity,
            "domain": domain,
            "tag": tag,
            "title": title,
            "metric": metric,
            "detail": detail,
        })

    # 1. Body / Phase execution
    if regime and not regime.get("provisional"):
        rate = regime["rate_kg_wk"]
        delta28 = regime["delta_28d_kg"]
        win_d = regime["window_days"]
        if mode == "cut":
            if delta28 <= -0.5:
                prog = (" · %.0f%% to %g kg goal" % (goal["progress_pct"], goal["high"])
                        if goal and "progress_pct" in goal else "")
                add_win(
                    "weight-cut-drop", "body", "Body",
                    "Weight down %.1f kg in %dd" % (abs(delta28), win_d),
                    "%+.2f kg/wk" % rate,
                    "Smoothed %.1f kg%s" % ((goal or {}).get("smooth_kg") or regime["anchor_kg"], prog),
                    92 if regime["pace_status"] == "on-track" else 80,
                )
            elif goal and (goal.get("lost_kg") or 0) >= 1.0 and regime["pace_status"] == "on-track":
                add_win(
                    "weight-cut-pace", "body", "Body",
                    "Cut pace locked in",
                    "%+.2f kg/wk" % rate,
                    "%.1f kg off peak · inside the −0.25 to −0.70 kg/wk band" % goal["lost_kg"],
                    82,
                )
        elif mode == "maintain":
            drift = regime.get("drift_from_anchor_kg")
            if drift is not None and abs(drift) <= 0.6 and win_d >= 14 and regime.get("real_readings_28d", 0) >= 4:
                add_win(
                    "weight-maintain-steady", "body", "Body",
                    "Weight holding steady",
                    "%.1f kg" % ((goal or {}).get("smooth_kg") or regime["anchor_kg"]),
                    "Within %+.1f kg of %.1f kg anchor over %dd" % (drift, regime["anchor_kg"], win_d),
                    84,
                )
        elif mode == "gain":
            if 0.12 <= rate <= 0.40:
                add_win(
                    "weight-gain-lean", "body", "Body",
                    "Controlled lean surplus",
                    "+%.2f kg/wk" % rate,
                    "Inside the +0.15 to +0.35 kg/wk lean-bulk corridor",
                    90,
                )

        if regime["pace_status"] == "aggressive":
            if mode == "cut":
                add_attn("warn", "body", "Body", "Cut running aggressive",
                         "%+.2f kg/wk" % rate,
                         "Faster than −0.70 kg/wk raises lean-mass and fatigue risk")
            elif mode == "gain":
                add_attn("warn", "body", "Body", "Surplus running fast",
                         "+%.2f kg/wk" % rate,
                         "Above +0.35 kg/wk increases fat-to-lean gain ratio")

    # 2. Tape & Body Composition (strictly past ±0.25 in noise floor)
    rows_by_k = {r["key"]: r for r in ((meas or {}).get("rows") or [])}
    waist = rows_by_k.get("waist")
    if waist and waist.get("change_in") is not None and not waist.get("flat") and waist["change_in"] < 0:
        pen, dated = _stale_tape_meta(waist.get("d"))
        add_win(
            "waist-drop", "body", "Tape",
            "Waist down %.2f in" % abs(waist["change_in"]),
            "%.2f in" % waist["in"],
            "Past ±%.2f in tape noise over %dd%s" % ((meas or {}).get("noise_in") or 0.25, waist.get("days") or 0, dated),
            (95 if mode in ("cut", "maintain") else 78) - pen,
        )

    ratios_list = (meas or {}).get("ratios") or []
    pref_ratios = ["shoulder_waist", "waist_height", "chest_waist", "waist_hip"]
    improving_ratios = [r for r in ratios_list if r.get("improving") and not r.get("flat")]
    if improving_ratios:
        improving_ratios.sort(key=lambda r: pref_ratios.index(r["key"]) if r["key"] in pref_ratios else 99)
        best_r = improving_ratios[0]
        pen, dated = _stale_tape_meta(best_r.get("d"))
        add_win(
            "ratio-improving", "body", "Shape",
            "%s improving" % best_r["label"],
            "%.2f" % best_r["latest"],
            "%+.3f over %dd · past noise floor%s" % (best_r["change"], best_r.get("days") or 0, dated),
            86 - pen,
        )

    if comp and comp.get("change") is not None and not comp.get("flat") and comp["change"] < 0:
        pen, dated = _stale_tape_meta(comp.get("d"))
        add_win(
            "bodyfat-down", "body", "Comp",
            "Body fat trending down",
            "%.1f%%" % comp["bodyfat"],
            "%+.1f%% over %dd · holding %.1f kg lean%s" % (
                comp["change"], comp.get("days") or 0, comp.get("lean_kg") or 0.0, dated),
            (88 if mode in ("cut", "maintain") else 75) - pen,
        )

    if mode in ("gain", "maintain"):
        waist_ok = (not waist) or waist.get("flat") or (waist.get("change_in") or 0) <= 0
        if waist_ok:
            for site_k in ("shoulders", "chest", "biceps"):
                sr = rows_by_k.get(site_k)
                if sr and sr.get("change_in") is not None and not sr.get("flat") and sr["change_in"] > 0:
                    pen, dated = _stale_tape_meta(sr.get("d"))
                    add_win(
                        "upper-tape-up", "body", "Tape",
                        "%s up +%.2f in" % (sr["label"], sr["change_in"]),
                        "%.2f in" % sr["in"],
                        "Measured gain while waist stayed steady over %dd%s" % (sr.get("days") or 0, dated),
                        87 - pen,
                    )
                    break

    # 3. Autonomic Recovery (Fitbit Air)
    if rec:
        hrv = rec.get("hrv")
        if hrv and hrv.get("baseline_ready"):
            q = hrv.get("quadrant")
            geo = hrv.get("s7_geo_ms") or hrv.get("s7")
            if q == "adapting" and (hrv.get("swc_low_ms") is None or geo >= hrv["swc_low_ms"]):
                cv_txt = " · CV %.1f%%" % hrv["cv7"] if hrv.get("cv7") is not None else ""
                above = hrv.get("swc_high_ms") is not None and geo >= hrv["swc_high_ms"] - 1.0
                add_win(
                    "hrv-adapting", "recovery", "Recovery",
                    "HRV adapting above baseline" if above else "HRV steady & adapting",
                    "%.1f ms" % geo,
                    "7d lnRMSSD in SWC (%.0f–%.0f ms)%s" % (
                        hrv.get("swc_low_ms") or 0, hrv.get("swc_high_ms") or 0, cv_txt),
                    88 if above else 79,
                )
            elif q in ("overreaching", "maladaptation"):
                sev = "bad" if q == "maladaptation" else "warn"
                add_attn(sev, "recovery", "Recovery", "HRV signals %s" % q,
                         "%.1f ms" % geo,
                         "7d lnRMSSD below SWC (CV %.1f%%) — consider a light day or deload" % (hrv.get("cv7") or 0.0))

        rhr = rec.get("rhr")
        if rhr and rhr.get("baseline_ready") and rhr.get("base_med") is not None:
            d_rhr = rhr["s7"] - rhr["base_med"]
            if d_rhr <= -0.8:
                add_win(
                    "rhr-drop", "recovery", "Recovery",
                    "Resting HR down %.1f bpm" % abs(d_rhr),
                    "%.1f bpm" % rhr["s7"],
                    "7d average below %.1f bpm 28d baseline" % rhr["base_med"],
                    86,
                )

        ad = rec.get("autonomic_depth") or {}
        dip = ad.get("dip")
        if dip:
            if dip.get("flag") in ("warn", "bad"):
                add_attn(dip["flag"], "recovery", "Recovery", "Blunted overnight HR dip",
                         "%.1f%%" % dip["latest"],
                         "Non-REM HR dipped less than 8% below daytime RHR")
            elif dip.get("s7") is not None and dip["s7"] >= 11.0:
                base_txt = " vs %.1f%% 28d median" % dip["base_med"] if dip.get("base_med") is not None else ""
                add_win(
                    "hr-dip-strong", "recovery", "Recovery",
                    "Deep nocturnal HR dip",
                    "%.1f%%" % dip["s7"],
                    "7d parasympathetic dip%s (target ≥10%%)" % base_txt,
                    76,
                )

        ent = ad.get("entropy")
        if ent and ent.get("flag") in ("warn", "bad"):
            add_attn(ent["flag"], "recovery", "Recovery", "HRV entropy dropped",
                     "%.2f bits" % ent["latest"],
                     "Lower beat-interval complexity vs %.2f 28d median" % (ent.get("base_med") or 0.0))

        dh = ad.get("deep_hrv")
        if dh and dh.get("baseline_ready") and (dh.get("s7_z") or 0) >= 0.5:
            add_win(
                "deep-hrv-up", "recovery", "Recovery",
                "Deep-sleep HRV elevated",
                "%.1f ms" % dh["s7"],
                "%+.1f ms vs all-night average (28d median %.1f ms)" % (
                    dh.get("vs_all_ms") or 0.0, dh.get("base_med") or 0.0),
                77,
            )

        # Guardrails attention
        for g in (rec.get("guardrails") or {}).values():
            if g and g.get("flag") in ("warn", "bad"):
                add_attn(
                    g["flag"], "recovery", "Guardrail",
                    "%s outside baseline" % g["label"],
                    "%s%s" % (g["latest"], g["unit"]),
                    "28d median %s%s — watch for early illness or strain" % (
                        g["base_med"] if g.get("base_med") is not None else "—", g["unit"]),
                )

        # 4. Sleep consistency & nadir
        sl = rec.get("sleep")
        if sl:
            sri = sl.get("sri")
            if sri and sri.get("latest") is not None:
                if sri["latest"] >= 80.0:
                    add_win(
                        "sleep-sri", "sleep", "Sleep",
                        "Consistent sleep schedule",
                        "%.1f SRI" % sri["latest"],
                        "14-day circadian regularity across %d paired nights" % sri["pairs"],
                        85,
                    )
                elif sri["latest"] < 70.0:
                    add_attn("warn", "sleep", "Sleep", "Sleep schedule irregular",
                             "%.1f SRI" % sri["latest"],
                             "Below 70 SRI over 14d — tighter wake times aid recovery")
            if sl.get("s7_min") is not None:
                if sl["s7_min"] >= SLEEP_GOAL_MIN and (sl.get("eff_s7") is None or sl["eff_s7"] >= 90.0):
                    h, m = divmod(int(round(sl["s7_min"])), 60)
                    eff_t = " at %.1f%% efficiency" % sl["eff_s7"] if sl.get("eff_s7") is not None else ""
                    add_win(
                        "sleep-volume", "sleep", "Sleep",
                        "Strong sleep volume",
                        "%dh %02dm" % (h, m),
                        "7-day average hitting 8h goal%s" % eff_t,
                        81,
                    )
                elif sl["s7_min"] < SLEEP_GOAL_MIN - 60:
                    h, m = divmod(int(round(sl["s7_min"])), 60)
                    add_attn("warn", "sleep", "Sleep", "Sleep debt accumulating",
                             "%dh %02dm" % (h, m),
                             "7-day average under 7h (8h goal) — prioritize recovery")

            nad = sl.get("nadir")
            if nad:
                latest_n = nad.get("latest") or {}
                if (nad.get("early_share_14d") or 0) >= 60.0:
                    add_win(
                        "sleep-nadir-early", "sleep", "Sleep",
                        "Early overnight HR recovery",
                        "%.0f%% early" % nad["early_share_14d"],
                        "Lowest sleep HR reached in first half across 14 nights",
                        75,
                    )
                elif latest_n.get("curve") == "hammock" and (latest_n.get("nadir_pct") or 100) <= 45.0:
                    add_win(
                        "sleep-nadir-hammock", "sleep", "Sleep",
                        "Textbook hammock sleep curve",
                        "%.0f%% nadir" % latest_n["nadir_pct"],
                        "Lowest HR (%.0f bpm) reached early in last night's sleep" % (
                            latest_n.get("nadir_bpm") or 0),
                        72,
                    )

        # 5. NEAT & Cardio
        neat = rec.get("neat") or {}
        st = neat.get("steps")
        drift = neat.get("drift_pct")
        if drift is not None and drift <= -10.0:
            add_attn("warn", "cardio", "NEAT", "Daily movement dropping",
                     "%+.1f%%" % drift,
                     "7d steps (%s) down vs 28d avg (%s) — watch for NEAT compensation" % (
                         _fmt(st["s7"]) if st else "—", _fmt(st["avg28"]) if st else "—"))
        elif st:
            if drift is not None and drift >= 5.0:
                add_win(
                    "steps-up", "cardio", "NEAT",
                    "Daily steps trending up",
                    "%s/d" % _fmt(st["s7"]),
                    "%+.1f%% vs 28d average (%s/d)" % (drift, _fmt(st["avg28"])),
                    80,
                )
            elif mode == "cut" and drift is not None and drift >= -5.0:
                add_win(
                    "neat-holding", "cardio", "NEAT",
                    "NEAT holding steady in cut",
                    "%s/d" % _fmt(st["s7"]),
                    "%+.1f%% vs 28d avg — no deficit-induced step collapse" % drift,
                    78,
                )

        azm7 = neat.get("azm_7d")
        if azm7 is not None and azm7 >= 200:
            az = neat.get("azm_zones_7d") or {}
            z_txt = ("%d Z2 · %d Cardio/Peak" % (az.get("fat_burn", 0), az.get("cardio", 0) + az.get("peak", 0))
                     if az else "Active Zone Minutes in the last 7 days")
            add_win(
                "azm-strong", "cardio", "Cardio",
                "Strong weekly cardio volume",
                "%d AZM" % azm7,
                z_txt,
                74,
            )

        cardio = rec.get("cardio") or {}
        fin_s = ((cardio.get("finishers") or {}).get("series") or [])
        effs = [x["hr_per_kmh"] for x in fin_s if x.get("hr_per_kmh") is not None]
        if len(effs) >= 4:
            rec_eff = sum(effs[-3:]) / 3.0
            old_eff = sum(effs[:-3]) / len(effs[:-3])
            if old_eff > 0 and (old_eff - rec_eff) / old_eff >= 0.03:
                add_win(
                    "cardio-eff", "cardio", "Cardio",
                    "Incline-walk efficiency up",
                    "%.1f bpm/kmh" % rec_eff,
                    "Lower HR per unit pace vs %.1f earlier finishers" % old_eff,
                    79,
                )

    # 6. Training & Strength
    all_lifts = {}
    for w_item in watch or []:
        all_lifts[w_item["name"]] = w_item
    for p in patterns or []:
        for l_item in p.get("lifts") or []:
            cur = all_lifts.get(l_item["name"])
            if cur is None or l_item["delta_pct"] > cur["delta_pct"]:
                all_lifts[l_item["name"]] = l_item
    lifts_list = sorted(all_lifts.values(), key=lambda x: -x["delta_pct"])
    if lifts_list and lifts_list[0]["delta_pct"] >= 2.0:
        best_l = lifts_list[0]
        add_win(
            "strength-pr", "training", "Strength",
            "%s up +%.1f%%" % (best_l["name"], best_l["delta_pct"]),
            "%.1f kg" % best_l["now"],
            "Recent best e1RM vs %.1f kg baseline" % best_l["base"],
            94 if mode == "gain" else 89,
        )
    if mode == "cut" and len(lifts_list) >= 3:
        holding = sum(1 for x in lifts_list if x["delta_pct"] >= -2.0)
        if holding / len(lifts_list) >= 0.75:
            add_win(
                "strength-holding-cut", "training", "Strength",
                "Holding strength through cut",
                "%d / %d lifts" % (holding, len(lifts_list)),
                "Tracked e1RMs within 2% of baseline",
                87,
            )

    if vol and vol.get("weeks"):
        last_i = vol.get("current", len(vol["weeks"]) - 1)
        prev_i = vol.get("latest", last_i)
        if prev_i == last_i and last_i > 0:
            prev_i = last_i - 1
        expect = vol.get("days_expected") or (block["days_per_week"] if block else 0)
        partial = expect > 0 and (vol.get("days_done") or 0) < expect
        judge = prev_i if partial else last_i
        in_mav = sum(1 for g in BROAD_GROUPS
                     if state(g, vol["sets"][g][judge]) in ("in MAV", "near MRV"))
        vt_short = [g for g in VTAPER
                    if state(g, vol["sets"][g][judge]) in ("under MEV", "none")]
        if not vt_short and in_mav >= 6:
            add_win(
                "volume-dialed", "training", "Volume",
                "Volume landmarks dialed in",
                "%d / %d MAV" % (in_mav, len(BROAD_GROUPS)),
                "All V-taper muscle groups at or above MEV",
                82 if mode == "gain" else 77,
            )
        elif vt_short:
            add_attn(
                "warn", "training", "Volume",
                "V-taper volume under MEV",
                ", ".join(vt_short),
                "Short of minimum effective volume in last completed week",
            )

    # Sort wins by score descending; enforce max 2 per domain in top 6 for balance
    candidates.sort(key=lambda c: (-c["score"], c["id"]))
    top_wins = []
    per_domain = Counter()
    for c in candidates:
        if len(top_wins) < 6 and per_domain[c["domain"]] < 2:
            top_wins.append({k: v for k, v in c.items() if k != "score"})
            per_domain[c["domain"]] += 1
    all_wins = [{k: v for k, v in c.items() if k != "score"} for c in candidates]

    sev_rank = {"bad": 0, "warn": 1}
    attention.sort(key=lambda a: (sev_rank.get(a["severity"], 2), a["domain"], a["title"]))

    return {
        "wins": top_wins,
        "all_wins": all_wins,
        "attention": attention,
    }


# --------------------------------------------------------------- narrative

def _fmt(n):
    return "{:,}".format(int(round(n)))


def _hour(h):
    return "%02d:00" % h


def build_facts(sessions, m, cal, lay, mon, yrs, cats, reps, e1rm, bw, life, dow):
    """Every number a deck quotes, pre-formatted. No arithmetic in the page."""
    f = {}
    first_year, this_year = yrs[0]["y"], yrs[-1]["y"]
    f["years"] = str(m["years"])
    f["first_year"] = str(first_year)
    f["this_year"] = str(this_year)
    f["exercises"] = str(m["exercises"])
    f["active_now"] = str(m["active_now"])

    # consistency
    first, last = sessions[0]["date"], sessions[-1]["date"]
    f["weeks_trained"] = _fmt(len(cal))
    f["weeks_total"] = _fmt((last - first).days // 7 + 1)
    f["layoff_count"] = str(len(lay))
    if lay:
        worst = max(lay, key=lambda g: g["days"])
        wd = datetime.fromisoformat(worst["from"]).date()
        f["worst_layoff"] = "%d-day stop from %d %s %d" % (
            worst["days"], wd.day, MONTH_NAMES[wd.month - 1], wd.year)
    gaps_by_year = Counter(int(g["from"][:4]) for g in lay)
    if gaps_by_year:
        frag, n = gaps_by_year.most_common(1)[0]
        f["frag_year"] = str(frag)
        f["frag_year_gaps"] = str(n)

    # frequency
    peak = max(mon, key=lambda x: x["sessions"])
    pd = datetime.strptime(peak["m"], "%Y-%m")
    f["peak_month_sessions"] = str(peak["sessions"])
    f["peak_month"] = "%s %d" % (MONTH_NAMES[pd.month - 1], pd.year)
    f["avg12_now"] = "%.1f" % mon[-1]["avg12"]
    f["avg12_low"] = "%.1f" % min(x["avg12"] for x in mon[11:]) if len(mon) > 11 else "—"
    f["ytd_sessions"] = str(yrs[-1]["sessions"])
    if len(yrs) > 1:
        f["last_year"] = str(yrs[-2]["y"])
        f["last_year_sessions"] = str(yrs[-2]["sessions"])

    # session shape
    f["median_session"] = "%d minutes" % yrs[-1]["median_min"]
    f["spy_first"] = "%.1f" % yrs[0]["spy"]
    low = min(yrs, key=lambda y: y["spy"])
    f["spy_min"] = "%.1f" % low["spy"]
    f["spy_min_year"] = str(low["y"])
    f["spy_now"] = "%.1f" % yrs[-1]["spy"]
    hi = max(yrs, key=lambda y: y["bw_share"])
    f["bw_peak"] = "%.0f%%" % hi["bw_share"]
    f["bw_peak_year"] = str(hi["y"])
    f["bw_now"] = "%.0f%%" % yrs[-1]["bw_share"]

    # balance
    idx = cats["years"].index(this_year)
    big3 = sum(cats["byYear"][c][idx] for c in ("Back", "Shoulders", "Chest"))
    all_big3 = sum(sum(cats["raw"][c]) for c in ("Back", "Shoulders", "Chest"))
    all_total = sum(sum(cats["raw"][c]) for c in CATEGORIES)
    f["big3_share"] = "%.0f%%" % (100 * all_big3 / all_total) if all_total else "—"
    f["big3_share_now"] = "%.0f%%" % big3
    f["leg_sets"] = _fmt(sum(cats["raw"]["Legs"]))
    f["leg_share_now"] = "%.1f%%" % cats["byYear"]["Legs"][idx]
    f["leg_share_first"] = "%.1f%%" % cats["byYear"]["Legs"][0]

    # rep ranges
    f["mid_share"] = "%.0f%%" % reps["overall"]["9–12"]
    f["heavy_share"] = "%.0f%%" % reps["overall"]["1–5"]
    f["heavy_first"] = "%.1f%%" % reps["byYear"]["1–5"][0]
    f["heavy_now"] = "%.1f%%" % reps["byYear"]["1–5"][-1]

    # strength
    if e1rm:
        best = max(e1rm, key=lambda p: p["best"])
        f["best_lift"] = best["name"]
        f["best_e1rm"] = "%.1f kg" % best["best"]
        f["best_year"] = best["best_date"][:4]
        f["e1rm_panels"] = str(len(e1rm))
        recent = [p for p in e1rm if p["best_date"][:4] == str(this_year)]
        f["e1rm_pb_now"] = str(len(recent))

    # bodyweight movements
    if bw["order"]:
        top = bw["order"][0]
        series = bw["reps"][top]
        peak_i = series.index(max(series))
        f["bw_top"] = top
        f["bw_top_peak"] = _fmt(max(series))
        f["bw_top_peak_year"] = str(bw["years"][peak_i])
        f["bw_top_now"] = _fmt(series[-1])
        f["bw_total_now"] = _fmt(sum(bw["reps"][n][-1] for n in bw["order"]))

    # rotation
    span_days = (last - first).days
    long_runners = sum(1 for r in life
                       if (datetime.fromisoformat(r["last"]).date()
                           - datetime.fromisoformat(r["first"]).date()).days
                       > span_days * 0.9)
    f["long_runners"] = str(long_runners)
    f["tracked_exercises"] = str(len(life))

    # timing
    by_year_hour = defaultdict(list)
    for ses in sessions:
        by_year_hour[ses["date"].year].append(ses["local"].hour)
    f["hour_first"] = _hour(int(_median(by_year_hour[first_year])))
    f["hour_now"] = _hour(int(_median(by_year_hour[this_year])))
    per_day = [sum(row) for row in dow]
    top_i = per_day.index(max(per_day))
    low_i = per_day.index(min(per_day))
    f["top_dow"] = DOW_NAMES[top_i]
    f["top_dow_n"] = str(per_day[top_i])
    f["low_dow"] = DOW_NAMES[low_i]
    f["low_dow_n"] = str(per_day[low_i])
    return f


def goal_facts(goal):
    f = {}
    f["goal_band"] = "%g kg" % goal["high"]
    if "latest_kg" not in goal:
        return f
    f["weight_now"] = "%.1f kg" % goal["smooth_kg"]
    f["weight_reading"] = "%.1f kg" % goal["latest_kg"]
    f["weight_date"] = goal["latest_date"]
    f["to_goal"] = ("reached" if goal["reached"]
                    else "%.1f kg" % abs(goal["to_goal_kg"]))
    f["lost_so_far"] = "%.1f kg" % goal["lost_kg"]
    f["peak_kg"] = "%.1f kg" % goal["peak_kg"]
    f["peak_date"] = goal["peak_date"]
    f["progress_pct"] = "%.0f%%" % goal["progress_pct"]
    return f


def volume_facts(vol, recent, watch):
    last = vol["latest"]
    prev = last - 1
    f = {}
    f["week_of"] = vol["weeks"][last]
    f["current_week_empty"] = "yes" if vol["current_week_empty"] else "no"
    total_now = vol["performed"][last]
    total_prev = vol["performed"][prev] if prev >= 0 else 0
    f["sets_this_week"] = "%g" % round(total_now, 1)
    f["sets_last_week"] = "%g" % round(total_prev, 1)
    f["sets_wow"] = ("%+g" % round(total_now - total_prev, 1)) if prev >= 0 else "—"
    f["sessions_this_week"] = str(vol["sessions"][last])
    f["tonnage_this_week"] = "{:,} kg".format(
        sum(vol["tonnage"][g][last] for g in BROAD_GROUPS))

    f["synergist_credit"] = str(SYNERGIST_CREDIT)
    states = {g: state(g, vol["sets"][g][last]) for g in BROAD_GROUPS}
    in_band = sum(1 for g in BROAD_GROUPS if states[g] in ("in MAV", "near MRV"))
    f["groups_in_mav"] = "%d of %d" % (in_band, len(BROAD_GROUPS))
    under = [g for g in BROAD_GROUPS if states[g] in ("under MEV", "none")]
    over = [g for g in BROAD_GROUPS if states[g] == "over MRV"]
    f["groups_under_mev"] = ", ".join(under) if under else "none"
    f["groups_over_mrv"] = ", ".join(over) if over else "none"
    f["groups_in_band"] = "%d of %d" % (in_band, len(BROAD_GROUPS))
    for g in VTAPER:
        f["v_" + g.lower()] = ("%g" % vol["sets"][g][last])
        f["v_" + g.lower() + "_wow"] = \
            ("%+g" % round(vol["sets"][g][last] - vol["sets"][g][prev], 1)) \
            if prev >= 0 else "—"

    if recent:
        f["last_session"] = recent[-1]["d"]
        f["last_session_sets"] = str(recent[-1]["sets"])
        span = [s["sets"] for s in recent]
        f["sets_per_session_recent"] = "%.1f" % (sum(span) / len(span))
    if watch:
        held = sum(1 for w in watch if w["delta_pct"] >= 0)
        f["lifts_watched"] = str(len(watch))
        f["lifts_holding"] = str(held)
        f["watch_worst"] = "%s %+.1f%%" % (watch[-1]["name"], watch[-1]["delta_pct"])
        f["watch_best"] = "%s %+.1f%%" % (watch[0]["name"], watch[0]["delta_pct"])
    return f


def notes(m, cats, sessions, has_fitbit=False):
    zero = sum(1 for ses in sessions for _n, s in all_sets(ses) if s["weight_kg"] == 0)
    out = [
        {"k": "Warmups", "v": "Excluded everywhere. Only work sets count toward "
                              "sets, reps, tonnage and volume."},
        {"k": "Effective sets", "v": "A set counts 1.0 for every muscle group it "
                                     "targets and %g for every group it only assists, "
                                     "so a pull up credits back in full and biceps in "
                                     "part. The 10-20 weekly band is written on that "
                                     "basis. Weekly totals are therefore fractional, "
                                     "and every tooltip shows the direct and indirect "
                                     "split behind the number."
                                     % SYNERGIST_CREDIT},
        {"k": "Cardio", "v": "Incline Walking and Elliptical Machine record minutes, "
                             "not repetitions. Both are dropped from every set and "
                             "rep statistic."},
        {"k": "Clock time", "v": "Liftosaur stores every timestamp as UTC and drops "
                                 "the local offset. The timing section adds 5 hours "
                                 "30 minutes and reads as IST."},
        {"k": "Unloaded sets", "v": "%s of %s sets carry no external load. They count "
                                    "as sets and reps, and add nothing to tonnage."
                                    % (_fmt(zero), _fmt(m["sets"]))},
        {"k": "Estimated 1RM", "v": "Epley, weight × (1 + reps ÷ 30), best set per "
                                    "training day. Sets above 15 reps are excluded — "
                                    "the formula breaks down there. Machine and cable "
                                    "loads are excluded: a stack number is not "
                                    "comparable between gyms."},
        {"k": "Unilateral sets", "v": "A 1x8|8 entry is one set. The load is counted "
                                      "once, not twice."},
        {"k": "Regime detection", "v": "Bodyweight regime (cut, maintain, or gain) is "
                                       "classified from the 28-day OLS weigh-in slope: "
                                       "≤ −0.15 kg/wk is cut, ±0.15 kg/wk is maintain, "
                                       "and ≥ +0.15 kg/wk is gain. In the absence of "
                                       "recent weigh-ins, the last logged weight is "
                                       "carried forward through the latest cron update "
                                       "so long gaps naturally register as maintenance."},
    ]
    if has_fitbit:
        out.extend([
            {"k": "lnRMSSD & CV", "v": "Overnight RMSSD HRV from Fitbit Air is "
                                       "log-transformed (lnRMSSD) to normalize right-skewed "
                                       "readings, smoothed over 7 days against a strictly-prior "
                                       "28-day Smallest Worthwhile Change band (±0.5 SD), and "
                                       "paired with 7-day lnRMSSD CV (Plews / Buchheit / Altini) "
                                       "to separate adapting, acute-load, overreaching, and "
                                       "maladaptation. Every physiological measure is also "
                                       "standardized to a directional z-score (+σ always better, "
                                       "0σ = your 28-day baseline, ≥ +1.0σ = Great) and an "
                                       "invertible 0–10 score (6 + 2·z) with no hidden weights."},
            {"k": "Autonomic depth", "v": "Non-REM HR dip % compares sleeping NREM heart rate "
                                          "against daytime RHR (healthy dip ≥10%). Shannon entropy "
                                          "measures beat-interval pattern complexity relative to "
                                          "your own 28-day baseline; drops signal reduced autonomic "
                                          "adaptability under systemic stress or muscle damage."},
            {"k": "Sleep & SRI", "v": "Sleep sessions bucket to their IST wake-up date. The "
                                      "Sleep Regularity Index (Phillips / Windred, 0–100) "
                                      "measures 24-hour sleep/wake state matching across 5-minute "
                                      "epochs over 14 days. Nocturnal HR nadir timing comes from "
                                      "30-minute heart-rate rollups during sleep."},
            {"k": "Guardrails", "v": "Overnight skin temperature delta, respiratory "
                                     "rate, and SpO2 stay quiet inside normal range "
                                     "and only flag on ≥1.5 SD / clinical-threshold "
                                     "shifts as early illness or overreaching cues."},
        ])
    if cats["unmapped"]:
        out.append({"k": "Unmapped", "v": "No muscle mapping for: "
                                          + ", ".join(cats["unmapped"]) + "."})
    return out


# --------------------------------------------------------------- assembly

def build(records, weights, customs, builtins, now=None, meas=None, fitbit=None):
    sessions = load_sessions(records)
    if not sessions:
        raise ValueError("no sessions parsed from history")
    if now is None:
        now = datetime.now(timezone.utc).date()

    names = {name for ses in sessions for name, _s in all_sets(ses)}
    cutoff = now - timedelta(days=365)
    active = {name for ses in sessions if ses["date"] >= cutoff
              for name, _s in all_sets(ses)}

    m = meta(sessions, len(active), len(names))
    cal = calendar_cells(sessions)
    lay = layoffs(sessions)
    mon = monthly(sessions)
    yrs = yearly(sessions)
    cats = category_shares(sessions, customs, builtins)
    reps = rep_shares(sessions)
    e1rm = e1rm_panels(sessions)
    bw = bodyweight_moves(sessions)
    life = lifespans(sessions, customs, builtins)
    dow = dow_matrix(sessions)
    series = bodyweight_series(weights)
    goal = goal_block(series)
    marks = milestones(series, goal)
    vol = weekly_volume(sessions, customs, builtins, now=now)
    recent = recent_sessions(sessions, customs, builtins)
    bodymap = muscle_week(sessions, customs, builtins)
    block = mesocycle(sessions, customs, builtins)
    watch = strength_watch(sessions, now)
    rec = recovery(fitbit, sessions, series, vol, recent)
    # weekly views anchor to the last week that holds training: on a Monday the
    # calendar week is empty and every reading off it would be a useless zero
    trained_through = sessions[-1]["date"]
    pats = pattern_series(sessions, trained_through)
    delts = delt_heads(sessions, trained_through)

    facts = build_facts(sessions, m, cal, lay, mon, yrs, cats, reps,
                        e1rm, bw, life, dow)
    facts.update(goal_facts(goal))
    facts.update(milestone_facts(marks, series))
    if block:
        vol["days_expected"] = block["days_per_week"]
    facts.update(volume_facts(vol, recent, watch))

    meas_out = measurements(meas)
    comp_out = composition(meas, goal.get("smooth_kg"))
    reg = detect_regime(series, goal, now=now)
    mom = momentum_highlights(reg, goal, meas_out, comp_out, vol, watch, pats, block, rec, now=now)

    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "meta": m,
        "goal": goal,
        "regime": reg,
        "momentum": mom,
        "milestones": marks,
        "weekly": vol,
        "recent": recent,
        "bodyMap": bodymap,
        "block": block,
        "landmarks": LANDMARKS,
        "watch": watch,
        "patterns": pats,
        "delts": delts,
        "vtaper": VTAPER,
        "groups": BROAD_GROUPS,
        "facts": facts,
        "calendar": cal,
        "layoffs": lay,
        "months": mon,
        "years": yrs,
        "categories": cats,
        "reps": reps,
        "e1rm": e1rm,
        "bodyweightMoves": bw,
        "lifespans": life,
        "dow": dow,
        "weight": series,
        "measurements": meas_out,
        "composition": comp_out,
        "recovery": rec,
        "notes": notes(m, cats, sessions, has_fitbit=rec is not None),
    }


def main():
    with open("history.json") as f:
        records = json.load(f)["records"]
    with open("weights.json") as f:
        weights = json.load(f)
    with open("custom_exercises.json") as f:
        customs = {e["name"]: e for e in json.load(f)["exercises"]}
    with open("muscle_map.json") as f:
        builtins = json.load(f)
    # Written by the same fetch, but a checkout from before tape measurements
    # existed still has to build.
    try:
        with open("measurements.json") as f:
            meas = json.load(f)
    except FileNotFoundError:
        meas = None
    try:
        with open("fitbit.json") as f:
            fitbit = json.load(f)
    except FileNotFoundError:
        fitbit = None

    report = build(records, weights, customs, builtins, meas=meas, fitbit=fitbit)
    with open("report.json", "w") as f:
        json.dump(report, f, separators=(",", ":"), allow_nan=False)
    print("report.json written — %d sessions, %d sets, %d exercises"
          % (report["meta"]["sessions"], report["meta"]["sets"],
             report["meta"]["exercises"]))


if __name__ == "__main__":
    main()
