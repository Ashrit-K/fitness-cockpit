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
               abs_warn=None, abs_bad=None, low_warn=None, low_bad=None):
    m = _rolling_metric(days_by_date, key, ndigits=ndigits)
    if not m:
        return None
    last = m["latest"]
    v = last["v"]
    z = last.get("z")
    flag = "ok"
    if (abs_bad is not None and abs(v) >= abs_bad) or \
       (low_bad is not None and v < low_bad) or \
       (z is not None and ((low_bad is not None and z <= -2.0) or
                           (low_bad is None and abs(z) >= 2.0))):
        flag = "bad"
    elif (abs_warn is not None and abs(v) >= abs_warn) or \
         (low_warn is not None and v < low_warn) or \
         (z is not None and ((low_warn is not None and z <= -1.5) or
                             (low_warn is None and abs(z) >= 1.5))):
        flag = "warn"
    return {
        "label": label,
        "unit": unit,
        "d": last["d"],
        "latest": v,
        "s7": m["s7"],
        "base_med": m["base_med"],
        "base_sd": m["base_sd"],
        "z": z,
        "flag": flag,
        "series": [{"d": r["d"], "v": r["v"]} for r in m["series"][-30:]],
    }


def recovery(fitbit, sessions, weight_series, weekly_vol, recent_sess):
    """Recovery, sleep, guardrails, NEAT, and load cross-checks from Fitbit Air.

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
        days_by_date[d] = row
    if not days_by_date:
        return None

    hrv = _rolling_metric(days_by_date, "hrv_ms", ndigits=1)
    rhr = _rolling_metric(days_by_date, "rhr_bpm", ndigits=1)

    guardrails = {
        "temp": _guardrail(days_by_date, "skin_temp_delta_c", "Skin temp Δ", "°C",
                           ndigits=2, abs_warn=0.5, abs_bad=0.8),
        "resp": _guardrail(days_by_date, "resp_rate", "Resp rate", "brpm",
                           ndigits=1),
        "spo2": _guardrail(days_by_date, "spo2_pct", "SpO2", "%",
                           ndigits=1, low_warn=95.0, low_bad=93.0),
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
            parts.append("HRV %.0f ms vs %.0f ms 28d median" % (hrv["s7"], hrv["base_med"]))
        if rhr and rhr["baseline_ready"]:
            delta_rhr = rhr["s7"] - rhr["base_med"]
            parts.append("RHR %+.1f bpm vs baseline" % delta_rhr)
        flagged = [g["label"] for g in guardrails.values() if g and g["flag"] != "ok"]
        if flagged:
            parts.append("flagged: " + ", ".join(flagged))
        reason = " · ".join(parts) if parts else "within personal 28d band"

    summary = {
        "status": status,
        "reason": reason,
        "last_date": max(days_by_date).isoformat(),
        "day_count": len(days_by_date),
    }

    # Sleep architecture, efficiency, and 14d midpoint consistency (IST)
    sleep_m = _rolling_metric(days_by_date, "sleep_min", ndigits=0)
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
                "eff": raw.get("sleep_efficiency"),
                "start_ist": raw.get("sleep_start_ist"),
                "end_ist": raw.get("sleep_end_ist"),
                "mid_min": raw.get("sleep_mid_min"),
            })
        last7 = sleep_series[-7:]
        effs = [x["eff"] for x in last7 if x["eff"] is not None]
        deep_sh = [100.0 * x["deep"] / x["total"]
                   for x in last7 if x["deep"] is not None and x["total"] > 0]
        rem_sh = [100.0 * x["rem"] / x["total"]
                  for x in last7 if x["rem"] is not None and x["total"] > 0]
        mids_14 = [x["mid_min"] for x in sleep_series[-14:] if x["mid_min"] is not None]
        sleep_block = {
            "series": sleep_series,
            "latest": sleep_series[-1],
            "s7_min": int(round(sleep_m["s7"])),
            "eff_s7": round(sum(effs) / len(effs), 1) if effs else None,
            "deep_pct_s7": round(sum(deep_sh) / len(deep_sh), 1) if deep_sh else None,
            "rem_pct_s7": round(sum(rem_sh) / len(rem_sh), 1) if rem_sh else None,
            "midpoint_sd_14d": round(_stdev(mids_14), 1) if len(mids_14) >= 2 else None,
        }

    # NEAT, Active Zone Minutes, VO2 max, and weekly cut vs. NEAT alignment
    steps_m = _rolling_metric(days_by_date, "steps", ndigits=0)
    steps_block = None
    if steps_m:
        all_step_vals = [r["v"] for r in steps_m["all_by_date"].values()]
        avg28 = round(sum(all_step_vals[-28:]) / len(all_step_vals[-28:])) if all_step_vals else None
        steps_block = {
            "series": [{"d": r["d"], "v": int(round(r["v"])), "s7": int(round(r["s7"]))}
                       for r in steps_m["series"]],
            "latest": int(round(steps_m["latest"]["v"])),
            "d": steps_m["latest"]["d"],
            "s7": int(round(steps_m["s7"])),
            "avg28": avg28,
        }

    sorted_dates = sorted(days_by_date)
    last_d = sorted_dates[-1]
    azm_cut = last_d - timedelta(days=6)
    azm_vals = [days_by_date[d]["azm"] for d in sorted_dates
                if d >= azm_cut and days_by_date[d].get("azm") is not None]
    azm_7d = int(sum(azm_vals)) if azm_vals else None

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

    anchor_mon = monday(last_d)
    neat_weeks = [anchor_mon - timedelta(weeks=11 - i) for i in range(12)]
    weekly_neat = []
    for wk in neat_weeks:
        rows = fb_by_wk.get(wk) or []
        prev_wk = wk - timedelta(weeks=1)
        rate = (round(wt_mean[wk] - wt_mean[prev_wk], 2)
                if wk in wt_mean and prev_wk in wt_mean else None)
        st_vals = [r["steps"] for r in rows if r.get("steps") is not None]
        az_vals = [r["azm"] for r in rows if r.get("azm") is not None]
        sl_vals = [r["sleep_min"] for r in rows if r.get("sleep_min") is not None]
        kc_vals = [r["total_kcal"] for r in rows if r.get("total_kcal") is not None]
        weekly_neat.append({
            "w": wk.isoformat(),
            "weight_rate_kg": rate,
            "steps_avg": round(sum(st_vals) / len(st_vals)) if st_vals else None,
            "azm_sum": int(sum(az_vals)) if az_vals else None,
            "sleep_avg_min": round(sum(sl_vals) / len(sl_vals)) if sl_vals else None,
            "kcal_avg": round(sum(kc_vals) / len(kc_vals)) if kc_vals else None,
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

    # Enrich recent sessions with prior-night sleep & morning HRV/RHR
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
        if rec:
            ses["rec"] = rec

    # Sleep-stratified session output (< 7h vs >= 7h), only when both buckets hold >= 3 sessions
    short_s, full_s = [], []
    for ses in sessions or []:
        raw = days_by_date.get(ses["date"])
        if not raw or raw.get("sleep_min") is None:
            continue
        pair = (n_sets(ses), tonnage(ses))
        (short_s if raw["sleep_min"] < 420 else full_s).append(pair)
    sleep_split = None
    if len(short_s) >= 3 and len(full_s) >= 3:
        sleep_split = {
            "threshold_min": 420,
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
        "sleep": sleep_block,
        "guardrails": guardrails,
        "neat": {
            "steps": steps_block,
            "azm_7d": azm_7d,
            "vo2_max": vo2_block,
            "weekly_neat": weekly_neat,
        },
        "weekly_load": weekly_load,
        "sleep_split": sleep_split,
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
    ]
    if has_fitbit:
        out.extend([
            {"k": "Autonomic band", "v": "Overnight RMSSD HRV and resting heart rate "
                                         "from Fitbit Air (Google Health API v4) are "
                                         "read against your strictly-prior 28-day "
                                         "median ± 1 SD. There is no black-box 0–100 "
                                         "readiness score: deviations show directly "
                                         "as z-scores against your own normal band."},
            {"k": "Sleep bucketing", "v": "Sleep sessions are assigned to their IST "
                                          "wake-up date. Midpoint consistency is the "
                                          "14-day SD of sleep midpoint relative to "
                                          "midnight so nights crossing 00:00 do not "
                                          "wrap or inflate variance."},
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

    return {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "meta": m,
        "goal": goal,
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
        "measurements": measurements(meas),
        "composition": composition(meas, goal.get("smooth_kg")),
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
        json.dump(report, f, separators=(",", ":"))
    print("report.json written — %d sessions, %d sets, %d exercises"
          % (report["meta"]["sessions"], report["meta"]["sets"],
             report["meta"]["exercises"]))


if __name__ == "__main__":
    main()
