import pytest

import report
from groups import muscles_for, synergists_for, weighted_groups


def rec(date, body, duration=3600):
    """Build one raw history record. `body` is the exercises block."""
    return {"id": date, "text": (
        f'{date} +00:00 / program: "P" / dayName: "D" / week: 1 / dayInWeek: 1 '
        f"/ duration: {duration}s / exercises: {{\n{body}\n}}"
    )}


def sessions(*records):
    return report.load_sessions(list(records))


# --------------------------------------------------------------- ingest

def test_cardio_excluded():
    s = sessions(rec("2026-01-05 09:00:00",
                     "  Incline Walking / 1x30 0kg\n  Bench Press / 3x8 60kg"))
    assert len(s) == 1
    assert [n for n, _ in report.all_sets(s[0])] == ["Bench Press"] * 3


def test_cardio_only_session_dropped():
    assert sessions(rec("2026-01-05 09:00:00", "  Incline Walking / 1x30 0kg")) == []


def test_warmups_excluded():
    s = sessions(rec("2026-01-05 09:00:00",
                     "  Bench Press / 2x8 60kg / warmup: 1x12 40kg"))
    assert report.n_sets(s[0]) == 2


def test_sessions_sorted_oldest_first():
    s = sessions(rec("2026-03-01 09:00:00", "  Bench Press / 1x8 60kg"),
                 rec("2026-01-01 09:00:00", "  Bench Press / 1x8 60kg"))
    assert [x["date"].month for x in s] == [1, 3]


# --------------------------------------------------------------- calendar

def test_calendar_buckets_by_iso_week():
    # 2026-01-05 and 2026-01-08 are both in ISO week 2 of 2026.
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 3x8 60kg"),
                 rec("2026-01-08 09:00:00", "  Bench Press / 2x8 60kg"))
    cells = report.calendar_cells(s)
    assert len(cells) == 1
    assert cells[0]["y"] == 2026 and cells[0]["w"] == 2
    assert cells[0]["n"] == 2 and cells[0]["s"] == 5
    assert cells[0]["d"] == "2026-01-05"   # the Monday of that week


def test_layoff_boundary_is_exclusive_at_21_days():
    body = "  Bench Press / 1x8 60kg"
    s = sessions(rec("2026-01-01 09:00:00", body),
                 rec("2026-01-22 09:00:00", body),   # exactly 21 days — not a layoff
                 rec("2026-02-20 09:00:00", body))   # 29 days — a layoff
    gaps = report.layoffs(s)
    assert len(gaps) == 1
    assert gaps[0] == {"from": "2026-01-22", "to": "2026-02-20", "days": 29}


def test_layoffs_use_distinct_days_not_records():
    body = "  Bench Press / 1x8 60kg"
    s = sessions(rec("2026-01-01 09:00:00", body),
                 rec("2026-01-01 18:00:00", body))
    assert report.layoffs(s) == []


# --------------------------------------------------------------- monthly

def test_monthly_fills_empty_months():
    body = "  Bench Press / 2x8 60kg"
    s = sessions(rec("2026-01-05 09:00:00", body),
                 rec("2026-04-05 09:00:00", body))
    mon = report.monthly(s)
    assert [m["m"] for m in mon] == ["2026-01", "2026-02", "2026-03", "2026-04"]
    assert [m["sessions"] for m in mon] == [1, 0, 0, 1]


def test_monthly_avg12_is_trailing():
    body = "  Bench Press / 1x8 60kg"
    s = sessions(rec("2026-01-05 09:00:00", body),
                 rec("2026-02-05 09:00:00", body),
                 rec("2026-02-06 09:00:00", body))
    mon = report.monthly(s)
    assert mon[0]["avg12"] == 1.0          # one month, one session
    assert mon[1]["avg12"] == 1.5          # (1 + 2) / 2


# --------------------------------------------------------------- yearly

def test_yearly_bodyweight_share_and_density():
    s = sessions(rec("2026-01-05 09:00:00",
                     "  Pull Up / 3x8 0kg\n  Bench Press / 1x8 60kg", duration=3000))
    y = report.yearly(s)[0]
    assert y["sets"] == 4
    assert y["spy"] == 4.0
    assert y["bw_share"] == 75.0
    assert y["median_min"] == 50
    assert y["tonnage"] == pytest.approx(8 * 60)


# --------------------------------------------------------------- rep bins

@pytest.mark.parametrize("reps,expected", [
    (1, "1–5"), (5, "1–5"), (6, "6–8"), (8, "6–8"), (9, "9–12"),
    (12, "9–12"), (13, "13–20"), (20, "13–20"), (21, "21+"), (60, "21+"),
])
def test_rep_bin_edges(reps, expected):
    s = sessions(rec("2026-01-05 09:00:00", f"  Bench Press / 1x{reps} 60kg"))
    dist = report.rep_shares(s)
    assert dist["overall"][expected] == 100.0


# --------------------------------------------------------------- strength

def test_epley():
    assert report.epley(100, 0) == 100
    assert report.epley(60, 10) == pytest.approx(80.0)


@pytest.mark.parametrize("name,free", [
    ("Bench Press, Dumbbell", True),
    ("Overhead Press", True),
    ("Seated Row, Leverage Machine", False),
    ("Lateral Raise, Cable", False),
    ("Lat Pulldown", False),
    ("Triceps Pushdown", False),
])
def test_free_weight_filter(name, free):
    assert report.is_free_weight(name) is free


def _many(name, days, reps=10, weight=60):
    out = []
    for i in range(days):
        out.append(rec("2026-01-%02d 09:00:00" % (i + 1),
                       f"  {name} / 1x{reps} {weight}kg"))
    return out


def test_e1rm_needs_minimum_days():
    s = sessions(*_many("Bench Press", report.MIN_E1RM_DAYS - 1))
    assert report.e1rm_panels(s) == []


def test_e1rm_takes_best_set_of_the_day_and_skips_high_reps():
    days = _many("Bench Press", report.MIN_E1RM_DAYS)
    days[0] = rec("2026-01-01 09:00:00",
                  "  Bench Press / 1x10 60kg, 1x5 70kg, 1x20 100kg")
    panels = report.e1rm_panels(sessions(*days))
    assert panels[0]["points"][0]["v"] == pytest.approx(81.7, abs=0.05)  # 70×(1+5/30)


def test_e1rm_excludes_machines():
    s = sessions(*_many("Seated Row, Leverage Machine", 30))
    assert report.e1rm_panels(s) == []


# --------------------------------------------------------------- bodyweight

def test_bodyweight_moves_need_mostly_unloaded_sets():
    loaded = [rec("2026-02-%02d 09:00:00" % (i + 1), "  Pull Up / 1x10 20kg")
              for i in range(28)]
    unloaded = [rec("2026-01-%02d 09:00:00" % (i + 1), "  Pull Up / 2x10 0kg")
                for i in range(28)]
    assert report.bodyweight_moves(sessions(*unloaded))["order"] == ["Pull Up"]
    assert report.bodyweight_moves(sessions(*(unloaded + loaded)))["order"] == []


def test_bodyweight_series_converts_pounds():
    series = report.bodyweight_series({"values": [
        {"date": "2026-01-01T00:00:00Z", "value": "100lb"},
        {"date": "2026-01-02T00:00:00Z", "value": "70kg"},
        {"date": "2026-01-02T12:00:00Z", "value": "72kg"},
    ]})
    assert series[0]["kg"] == pytest.approx(45.36, abs=0.01)
    assert series[1]["kg"] == pytest.approx(71.0)


# --------------------------------------------------------------- rotation

def test_lifespans_bounds_and_floor():
    rare = rec("2026-01-01 09:00:00", "  Front Raise / 1x10 10kg")
    common = [rec("2026-0%d-01 09:00:00" % m, "  Bench Press / 5x8 60kg")
              for m in (1, 2, 3)]
    life = report.lifespans(sessions(rare, *common), {}, {})
    assert [r["name"] for r in life] == ["Bench Press"]
    assert life[0]["first"] == "2026-01-01"
    assert life[0]["last"] == "2026-03-01"
    assert life[0]["sets"] == 15


# --------------------------------------------------------------- timing

def test_dow_matrix_applies_ist_offset():
    # 2026-01-05 is a Monday. 20:00 UTC + 5:30 = 01:30 Tuesday.
    s = sessions(rec("2026-01-05 20:00:00", "  Bench Press / 1x8 60kg"))
    m = report.dow_matrix(s)
    assert m[1][1] == 1
    assert sum(sum(row) for row in m) == 1


def test_dow_matrix_shape():
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 1x8 60kg"))
    m = report.dow_matrix(s)
    assert len(m) == 7 and all(len(row) == 24 for row in m)


# --------------------------------------------------------------- categories

MAP = {"Bench Press": ["Pectoralis Major Sternal Head", "Triceps Brachii"],
       "Lat Pulldown": ["Latissimus Dorsi"]}


def test_category_share_counts_a_set_once_per_category():
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 1x8 60kg"))
    cats = report.category_shares(s, {}, MAP)
    assert cats["raw"]["Chest"] == [1]
    assert cats["raw"]["Arms"] == [1]
    assert cats["byYear"]["Chest"] == [50.0]


def test_equipment_suffix_falls_back_to_base_name():
    assert muscles_for("Lat Pulldown, Leverage Machine", {}, MAP) == ["Latissimus Dorsi"]
    assert muscles_for("Nothing At All, Cable", {}, MAP) == []


def test_unmapped_names_are_reported():
    s = sessions(rec("2026-01-05 09:00:00", "  Mystery Lift / 1x8 60kg"))
    assert report.category_shares(s, {}, MAP)["unmapped"] == ["Mystery Lift"]


# --------------------------------------------------------------- set credit

# the shape muscle_map.py writes now: target and synergist muscles per exercise
MAP2 = {
    "Pull Up": {"target": ["Latissimus Dorsi"],
                "synergist": ["Biceps Brachii", "Brachialis", "Teres Major"]},
    "Incline Bench Press": {"target": ["Pectoralis Major Clavicular Head"],
                            "synergist": ["Pectoralis Major Sternal Head",
                                          "Triceps Brachii", "Deltoid Anterior"]},
}


def test_a_targeted_group_scores_one_and_an_assisted_group_a_half():
    w = weighted_groups("Pull Up", {}, MAP2)
    assert w == {"Back": 1.0, "Biceps": 0.5}


def test_a_group_that_is_both_target_and_synergist_scores_one():
    # both pec heads map to Chest — one is the target, so Chest is not halved
    w = weighted_groups("Incline Bench Press", {}, MAP2)
    assert w["Chest"] == 1.0
    assert w["Triceps"] == 0.5
    assert w["Shoulders"] == 0.5


def test_flat_legacy_map_still_reads_as_targets_only():
    assert weighted_groups("Bench Press", {}, MAP) == {"Chest": 1.0, "Triceps": 1.0}
    assert synergists_for("Bench Press", {}, MAP) == []


def test_custom_exercise_synergists_score_a_half():
    customs = {"Bird Dog": {"name": "Bird Dog",
                            "targetMuscles": ["Erector Spinae"],
                            "synergistMuscles": ["Obliques"]}}
    assert weighted_groups("Bird Dog", customs, {}) == {"Back": 1.0, "Core": 0.5}


def test_equipment_suffix_falls_back_for_the_weighted_lookup():
    assert weighted_groups("Pull Up, Band", {}, MAP2) == {"Back": 1.0, "Biceps": 0.5}


def test_weekly_volume_credits_targets_fully_and_assists_by_half():
    s = sessions(rec("2026-01-05 09:00:00", "  Pull Up / 4x8 0kg"))
    w = report.weekly_volume(s, {}, MAP2, weeks=1,
                             now=report.datetime(2026, 1, 7).date())
    assert w["sets"]["Back"] == [4.0]
    assert w["sets"]["Biceps"] == [2.0]
    assert w["direct"]["Back"] == [4] and w["indirect"]["Back"] == [0]
    assert w["direct"]["Biceps"] == [0] and w["indirect"]["Biceps"] == [4]


def test_weekly_volume_reports_sets_performed_separately_from_credit():
    s = sessions(rec("2026-01-05 09:00:00", "  Pull Up / 4x8 0kg"))
    w = report.weekly_volume(s, {}, MAP2, weeks=1,
                             now=report.datetime(2026, 1, 7).date())
    credited = sum(w["sets"][g][0] for g in w["sets"])
    assert w["performed"] == [4]          # four sets were done
    assert credited == 6.0                # they credit six group-sets


def test_weekly_tonnage_is_credited_the_same_way():
    s = sessions(rec("2026-01-05 09:00:00", "  Incline Bench Press / 2x10 50kg"))
    w = report.weekly_volume(s, {}, MAP2, weeks=1,
                             now=report.datetime(2026, 1, 7).date())
    assert w["tonnage"]["Chest"] == [2 * 10 * 50]
    assert w["tonnage"]["Triceps"] == [2 * 10 * 50 * 0.5]


def test_recent_sessions_carry_the_direct_count_for_the_tooltip():
    s = sessions(rec("2026-01-05 09:00:00", "  Pull Up / 3x8 0kg"))
    out = report.recent_sessions(s, {}, MAP2, n=1)
    assert out[0]["groups"] == {"Back": 3.0, "Biceps": 1.5}
    assert out[0]["direct"] == {"Back": 3}


# --------------------------------------------------------------- goal

def test_goal_block_measures_the_gap_to_the_goal():
    series = [{"d": "2026-01-01", "kg": 72.0}, {"d": "2026-03-01", "kg": 69.5}]
    g = report.goal_block(series)
    assert g["high"] == report.GOAL_KG
    assert g["to_goal_kg"] == round(69.5 - report.GOAL_KG, 1)
    assert g["reached"] is False
    assert g["peak_kg"] == 72.0
    assert g["lost_kg"] == 2.5
    assert g["progress_pct"] == pytest.approx(
        100 * 2.5 / (72.0 - report.GOAL_KG), abs=0.1)


def test_goal_block_reports_the_goal_as_reached_at_or_under_it():
    g = report.goal_block([{"d": "2026-01-01", "kg": 70.0},
                           {"d": "2026-03-01", "kg": report.GOAL_KG}])
    assert g["reached"] is True
    assert g["progress_pct"] == 100.0
    below = report.goal_block([{"d": "2026-01-01", "kg": 70.0},
                               {"d": "2026-03-01", "kg": report.GOAL_KG - 1}])
    assert below["reached"] is True


def test_goal_block_survives_an_empty_series():
    assert report.goal_block([]) == {"low": report.GOAL_KG, "high": report.GOAL_KG}


# --------------------------------------------------------------- weekly volume

def test_weekly_volume_counts_a_set_once_per_group():
    # Bench Press maps to Chest and Arms-side Triceps; each gets one count per set.
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 2x8 60kg"))
    w = report.weekly_volume(s, {}, MAP, weeks=2,
                             now=report.datetime(2026, 1, 7).date())
    assert w["weeks"] == ["2025-12-29", "2026-01-05"]
    assert w["sets"]["Chest"] == [0, 2]
    assert w["sets"]["Triceps"] == [0, 2]
    assert w["tonnage"]["Chest"] == [0, 2 * 8 * 60]
    assert w["sessions"] == [0, 1]


def test_weekly_volume_does_not_double_count_two_heads_of_one_group():
    both_heads = {"Incline Press": ["Pectoralis Major Clavicular Head",
                                    "Pectoralis Major Sternal Head"]}
    s = sessions(rec("2026-01-05 09:00:00", "  Incline Press / 3x8 40kg"))
    w = report.weekly_volume(s, {}, both_heads, weeks=1,
                             now=report.datetime(2026, 1, 7).date())
    assert w["sets"]["Chest"] == [3]


def test_weekly_volume_window_ends_on_the_current_week():
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 1x8 60kg"),
                 rec("2025-11-03 09:00:00", "  Bench Press / 1x8 60kg"))
    w = report.weekly_volume(s, {}, MAP, weeks=4,
                             now=report.datetime(2026, 1, 8).date())
    assert w["weeks"][-1] == "2026-01-05"
    assert len(w["weeks"]) == 4
    assert sum(w["sets"]["Chest"]) == 1          # the November session falls outside


# --------------------------------------------------------------- sessions

def test_recent_sessions_keeps_the_tail_in_order():
    records = _many("Bench Press", 30)
    out = report.recent_sessions(sessions(*records), {}, MAP, n=5)
    assert len(out) == 5
    assert [o["d"] for o in out] == ["2026-01-%02d" % d for d in range(26, 31)]
    assert out[0]["sets"] == 1
    assert out[0]["groups"] == {"Chest": 1, "Triceps": 1}
    assert out[0]["minutes"] == 60


# --------------------------------------------------------------- strength watch

def _on(date, name, reps, weight):
    return rec(date + " 09:00:00", "  %s / 1x%d %skg" % (name, reps, weight))


def test_strength_watch_compares_recent_against_the_year_before():
    base = [_on("2026-01-%02d" % (i + 1), "Bench Press", 10, 60) for i in range(4)]
    recent = [_on("2026-06-%02d" % (i + 1), "Bench Press", 10, 66) for i in range(4)]
    out = report.strength_watch(sessions(*(base + recent)),
                                report.datetime(2026, 6, 20).date())
    assert len(out) == 1
    assert out[0]["name"] == "Bench Press"
    assert out[0]["base"] == pytest.approx(80.0)
    assert out[0]["now"] == pytest.approx(88.0)
    assert out[0]["delta_pct"] == pytest.approx(10.0)
    assert out[0]["days"] == 4


def test_strength_watch_needs_both_windows():
    only_recent = [_on("2026-06-%02d" % (i + 1), "Bench Press", 10, 60) for i in range(4)]
    assert report.strength_watch(sessions(*only_recent),
                                 report.datetime(2026, 6, 20).date()) == []


def test_strength_watch_skips_machines():
    name = "Seated Row, Leverage Machine"
    base = [_on("2026-01-%02d" % (i + 1), name, 10, 60) for i in range(4)]
    recent = [_on("2026-06-%02d" % (i + 1), name, 10, 70) for i in range(4)]
    assert report.strength_watch(sessions(*(base + recent)),
                                 report.datetime(2026, 6, 20).date()) == []


# --------------------------------------------------------------- assembly

def test_build_produces_every_section():
    records = _many("Bench Press", 20) + [
        rec("2026-02-01 09:00:00", "  Pull Up / 3x10 0kg")]
    out = report.build(records, {"values": []}, {}, MAP,
                       now=report.datetime(2026, 2, 2).date())
    for key in ("meta", "goal", "weekly", "recent", "watch", "vtaper", "groups",
                "facts", "calendar", "layoffs", "months", "years", "categories",
                "reps", "e1rm", "bodyweightMoves", "lifespans", "dow", "weight",
                "notes"):
        assert key in out
    assert out["vtaper"] == ["Back", "Shoulders", "Chest"]
    assert out["meta"]["sessions"] == 21
    assert out["meta"]["active_now"] == 2


def test_build_rejects_empty_history():
    with pytest.raises(ValueError):
        report.build([], {"values": []}, {}, {})


# --------------------------------------------------------------- re-weighs

def test_a_reweigh_minutes_later_replaces_the_reading():
    series = report.bodyweight_series({"values": [
        {"date": "2026-08-15T03:14:00.000Z", "value": "69kg"},
        {"date": "2026-08-15T03:18:00.000Z", "value": "69.5kg"},
    ]})
    assert series == [{"d": "2026-08-15", "kg": 69.5}]


def test_readings_hours_apart_still_average():
    series = report.bodyweight_series({"values": [
        {"date": "2026-08-10T00:40:00.000Z", "value": "70.7kg"},
        {"date": "2026-08-10T17:00:00.000Z", "value": "70.2kg"},
    ]})
    assert series == [{"d": "2026-08-10", "kg": 70.45}]


def test_a_run_of_reweighs_keeps_only_the_last():
    series = report.bodyweight_series({"values": [
        {"date": "2026-08-15T03:00:00.000Z", "value": "70kg"},
        {"date": "2026-08-15T03:05:00.000Z", "value": "69.8kg"},
        {"date": "2026-08-15T03:10:00.000Z", "value": "69.5kg"},
    ]})
    assert series == [{"d": "2026-08-15", "kg": 69.5}]


# --------------------------------------------------------------- intensity

def test_load_per_set_ignores_unloaded_sets():
    # 2 loaded sets carrying 500 kg each, plus bodyweight work that carries none
    s = sessions(rec("2026-01-05 09:00:00",
                     "  Bench Press / 2x10 50kg\n  Pull Up / 5x10 0kg"))
    w = report.weekly_volume(s, {}, MAP, weeks=1,
                             now=report.datetime(2026, 1, 7).date())
    it = w["intensity"]
    assert it["loaded_sets"] == [2]          # the five pull-up sets are out
    assert it["tonnage"] == [1000]
    assert it["kg_per_set"] == [500.0]       # not 1000/7
    assert it["kg_per_rep"] == [50.0]


def test_load_per_set_is_zero_for_a_week_with_no_loaded_work():
    s = sessions(rec("2026-01-05 09:00:00", "  Pull Up / 3x10 0kg"))
    w = report.weekly_volume(s, {}, MAP, weeks=1,
                             now=report.datetime(2026, 1, 7).date())
    assert w["intensity"]["kg_per_set"] == [0.0]


def test_load_per_set_by_group_is_credit_weighted():
    # one exercise, Chest targeted and Triceps assisting — both see the same
    # work per set, because the credit cancels in the ratio
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 2x10 50kg"))
    w = report.weekly_volume(s, {}, MAP, weeks=1,
                             now=report.datetime(2026, 1, 7).date())
    by = w["intensity"]["by_group"]
    assert by["Chest"] == [500.0]
    assert by["Triceps"] == [500.0]


def test_the_headline_week_falls_back_when_the_current_one_is_empty():
    # trained in the week of 5 Jan, nothing in the week of 12 Jan
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 3x10 50kg"))
    w = report.weekly_volume(s, {}, MAP, weeks=2,
                             now=report.datetime(2026, 1, 14).date())
    assert w["weeks"] == ["2026-01-05", "2026-01-12"]
    assert w["current_week_empty"] is True
    assert w["latest"] == 0                  # headline the week that holds work
    assert w["performed"] == [3, 0]


# --------------------------------------------------------------- smoothing

def test_the_headline_weight_is_smoothed_not_the_last_reading():
    series = [{"d": "2026-08-13", "kg": 69.6},
              {"d": "2026-08-14", "kg": 69.5},
              {"d": "2026-08-15", "kg": 69.5},
              {"d": "2026-08-16", "kg": 69.9},
              {"d": "2026-08-17", "kg": 69.9}]
    est = report.smoothed_weight(series)
    assert est < 69.9                       # the spike does not become the headline
    assert 69.5 < est < 69.9                # but it does pull the estimate up


def test_a_lone_reading_is_its_own_estimate():
    assert report.smoothed_weight([{"d": "2026-08-17", "kg": 70.0}]) == 70.0


def test_smoothing_ignores_readings_outside_the_window():
    series = [{"d": "2026-01-01", "kg": 90.0},     # months old, must not count
              {"d": "2026-08-16", "kg": 70.0},
              {"d": "2026-08-17", "kg": 70.0}]
    assert report.smoothed_weight(series) == 70.0


def test_the_goal_gap_is_measured_from_the_estimate():
    series = [{"d": "2026-08-16", "kg": 69.0},
              {"d": "2026-08-17", "kg": 70.0}]
    g = report.goal_block(series)
    est = report.smoothed_weight(series)
    assert g["smooth_kg"] == est
    assert g["latest_kg"] == 70.0            # the reading is still reported
    assert g["to_goal_kg"] == round(est - report.GOAL_KG, 1)


# --------------------------------------------------------------- block clock

def _block(date, week, day, body="  Bench Press / 3x8 60kg"):
    return {"id": date, "text": (
        f'{date} 09:00:00 +00:00 / program: "P4" / dayName: "D{day}" / week: {week} '
        f"/ dayInWeek: {day} / duration: 3600s / exercises: {{\n{body}\n}}")}


def test_a_finished_week_puts_the_next_one_on_the_chart_empty():
    recs = [_block("2026-08-%02d" % (4 + i), 1, i + 1) for i in range(4)]
    b = report.mesocycle(sessions(*recs), {}, MAP)
    assert [w["week"] for w in b["weeks"]] == [1, 2]
    assert b["weeks"][0]["status"] == "complete"
    assert b["weeks"][1]["status"] == "not started"
    assert b["weeks"][1]["performed"] == 0
    assert b["current_week"] == 2 and b["current_day"] == 0


def test_a_week_in_progress_is_the_current_one_and_no_ghost_is_added():
    recs = [_block("2026-08-%02d" % (4 + i), 1, i + 1) for i in range(4)]
    recs += [_block("2026-08-11", 2, 1), _block("2026-08-12", 2, 2)]
    b = report.mesocycle(sessions(*recs), {}, MAP)
    assert [w["week"] for w in b["weeks"]] == [1, 2]
    assert b["weeks"][1]["status"] == "in progress"
    assert b["current_week"] == 2 and b["current_day"] == 2


def test_weekly_reports_the_current_week_and_how_far_into_it_we_are():
    s = sessions(rec("2026-01-05 09:00:00", "  Bench Press / 3x8 60kg"))
    w = report.weekly_volume(s, {}, MAP, weeks=2,
                             now=report.datetime(2026, 1, 14).date())
    assert w["current"] == 1                 # the calendar week in progress
    assert w["days_done"] == 0               # nothing logged in it yet
    assert w["latest"] == 0                  # the week that does hold work
    assert w["current_week_empty"] is True


# --------------------------------------------------------------- tape

def meas(key, *pairs):
    """measurements.json shape: key -> [{date, value}] with a unit suffix."""
    return {"keys": {key: [{"date": d + "T04:00:00.000Z", "value": v}
                           for d, v in pairs]}}


def test_length_units_convert():
    from lifto_parse import parse_length
    assert parse_length("34in") == pytest.approx(86.36)
    assert parse_length("86.36cm") == pytest.approx(86.36)
    assert parse_length("34") == pytest.approx(34.0)


def test_tape_row_reports_change_against_previous():
    m = report.measurements(meas("waist", ("2026-08-22", "34.25in"),
                                 ("2026-08-29", "34in")))
    row = m["rows"][0]
    assert row["label"] == "Waist"
    assert row["in"] == 34.0
    assert row["change_in"] == -0.25
    assert row["days"] == 7


def test_change_inside_tape_noise_is_flat():
    m = report.measurements(meas("waist", ("2026-08-22", "34.1in"),
                                 ("2026-08-29", "34in")))
    assert m["rows"][0]["flat"] is True


def test_first_reading_has_no_change():
    m = report.measurements(meas("waist", ("2026-08-29", "34in")))
    row = m["rows"][0]
    assert row["n"] == 1
    assert "change_in" not in row


def test_same_day_reading_replaces_earlier_one():
    values = {"keys": {"waist": [
        {"date": "2026-08-29T04:00:00.000Z", "value": "34.5in"},
        {"date": "2026-08-29T04:05:00.000Z", "value": "34in"},
    ]}}
    m = report.measurements(values)
    assert m["rows"][0]["in"] == 34.0
    assert m["rows"][0]["n"] == 1


def sites(day, **cm_or_in):
    return {"keys": {k: [{"date": day + "T04:00:00.000Z", "value": v}]
                     for k, v in cm_or_in.items()}}


def by_key(rows):
    return {r["key"]: r for r in rows}


def test_ratio_is_unitless():
    imperial = report.measurements(
        sites("2026-08-29", shoulders="45in", waist="34in"))["ratios"]
    metric = report.measurements(
        sites("2026-08-29", shoulders="114.3cm", waist="86.36cm"))["ratios"]
    assert by_key(imperial)["shoulder_waist"]["latest"] == pytest.approx(1.324, abs=1e-3)
    # the same body in centimetres has to give the same number
    assert (by_key(metric)["shoulder_waist"]["latest"]
            == pytest.approx(by_key(imperial)["shoulder_waist"]["latest"], abs=1e-3))


def test_ratio_needs_both_of_its_sites():
    """A waist alone still yields waist-to-height — height is a constant, not
    a measurement — but nothing that needs a second tape site."""
    got = by_key(report.measurements(meas("waist", ("2026-08-29", "34in")))["ratios"])
    assert set(got) == {"waist_height"}


def test_every_ratio_derives_from_four_sites():
    m = report.measurements(sites("2026-08-29", shoulders="45in", chest="38in",
                                  waist="34in", hips="37in"))
    got = by_key(m["ratios"])
    assert set(got) == {"shoulder_waist", "waist_height", "chest_waist",
                        "shoulder_chest", "shoulder_hip", "waist_hip"}
    assert got["waist_hip"]["latest"] == pytest.approx(34 / 37, abs=1e-3)
    assert got["waist_hip"]["good"] == "down"
    assert got["shoulder_chest"]["target"] is None


def test_ratio_improving_follows_its_own_direction():
    """Waist-to-hip improves going down; shoulder-to-waist improves going up."""
    keys = {"keys": {
        "shoulders": [{"date": "2026-08-22T04:00:00.000Z", "value": "44in"},
                      {"date": "2026-08-29T04:00:00.000Z", "value": "45in"}],
        "waist": [{"date": "2026-08-22T04:00:00.000Z", "value": "36in"},
                  {"date": "2026-08-29T04:00:00.000Z", "value": "34in"}],
        "hips": [{"date": "2026-08-22T04:00:00.000Z", "value": "37in"},
                 {"date": "2026-08-29T04:00:00.000Z", "value": "37in"}],
    }}
    got = by_key(report.measurements(keys)["ratios"])
    assert got["shoulder_waist"]["change"] > 0
    assert got["shoulder_waist"]["improving"] is True
    assert got["waist_hip"]["change"] < 0
    assert got["waist_hip"]["improving"] is True


def test_ratio_move_inside_inherited_noise_is_flat():
    """A quarter inch on the waist alone must not read as a shape change."""
    keys = {"keys": {
        "shoulders": [{"date": "2026-08-22T04:00:00.000Z", "value": "45in"},
                      {"date": "2026-08-29T04:00:00.000Z", "value": "45in"}],
        "waist": [{"date": "2026-08-22T04:00:00.000Z", "value": "34.25in"},
                  {"date": "2026-08-29T04:00:00.000Z", "value": "34in"}],
    }}
    row = by_key(report.measurements(keys)["ratios"])["shoulder_waist"]
    assert row["flat"] is True
    assert 0 < row["change"] < row["noise"]


def test_ratio_noise_grows_as_the_denominator_shrinks():
    """A ratio over a small waist is jumpier than one over a large waist."""
    assert report.ratio_noise(114.3, 70.0) > report.ratio_noise(114.3, 100.0)


def test_missing_measurements_file_is_not_fatal():
    m = report.measurements(None)
    assert m["rows"] == [] and m["ratios"] == []


def test_unmeasured_sites_are_dropped_not_blank():
    m = report.measurements(meas("waist", ("2026-08-29", "34in")))
    assert [r["key"] for r in m["rows"]] == ["waist"]


def test_next_mark_is_the_nearest_uncleared_rung_in_its_own_direction():
    """Shoulder-to-waist climbs to its rungs; waist-to-hip descends to them."""
    m = report.measurements(sites("2026-08-29", shoulders="45in", chest="38in",
                                  waist="34in", hips="37in"))
    got = by_key(m["ratios"])
    # 1.324 climbing: 1.40 is next, none cleared
    assert got["shoulder_waist"]["next_mark"] == 1.40
    assert got["shoulder_waist"]["cleared"] == 0
    # 0.919 descending: 0.95 is already cleared, 0.90 is next
    assert got["waist_hip"]["next_mark"] == 0.90
    assert got["waist_hip"]["cleared"] == 1


def test_ratio_past_every_rung_has_no_next_mark():
    m = report.measurements(sites("2026-08-29", shoulders="60in", waist="30in"))
    row = by_key(m["ratios"])["shoulder_waist"]
    assert row["latest"] == pytest.approx(2.0)
    assert "next_mark" not in row
    assert row["cleared"] == len(row["marks"])


def test_ratio_without_a_target_keeps_no_rungs():
    m = report.measurements(sites("2026-08-29", shoulders="45in", chest="38in"))
    row = by_key(m["ratios"])["shoulder_chest"]
    assert row["target"] is None and row["marks"] == []
    assert "next_mark" not in row


def test_waist_to_height_uses_the_height_constant():
    m = report.measurements(meas("waist", ("2026-08-29", "83cm")))
    row = by_key(m["ratios"])["waist_height"]
    assert row["latest"] == pytest.approx(83.0 / report.HEIGHT_CM, abs=1e-3)


def test_an_exact_denominator_contributes_no_noise():
    """Height is not measured, so only the waist can wobble the ratio."""
    waist, height = 86.4, report.HEIGHT_CM
    both_noisy = report.ratio_noise(waist, height)
    waist_only = report.ratio_noise(waist, height, den_noise_cm=0.0)
    assert waist_only < both_noisy
    assert waist_only == pytest.approx(report.TAPE_NOISE_CM / height, abs=1e-6)


def test_e1rm_drops_a_lift_out_of_rotation():
    """A press last touched two years ago is history, not held strength."""
    live = _many("Bench Press", report.MIN_E1RM_DAYS)
    stale = [rec("2024-01-%02d 09:00:00" % (i + 1), "  Overhead Press / 1x10 60kg")
             for i in range(report.MIN_E1RM_DAYS)]
    names = [p["name"] for p in report.e1rm_panels(sessions(*(live + stale)))]
    assert "Bench Press" in names
    assert "Overhead Press" not in names


def test_rotation_is_grouped_by_muscle_group():
    body_back = "  Pull Up / 10x8 0kg"
    body_chest = "  Bench Press / 10x8 60kg"
    # chest logged first, so a first-seen sort would put it on top
    s = sessions(rec("2020-01-01 09:00:00", body_chest),
                 rec("2021-01-01 09:00:00", body_back))
    rows = report.lifespans(s, {}, {})
    groups = [r["group"] for r in rows]
    assert groups == sorted(groups, key=lambda g: report.BROAD_GROUPS.index(g))


def test_navy_bodyfat_matches_the_published_formula():
    """Hodgdon & Beckett 1984, in inches: 86.010·log10(w−n) − 70.041·log10(h) + 36.76."""
    import math
    waist_cm, neck_cm, h_cm = 86.36, 35.24, 166.0
    gap = (waist_cm - neck_cm) / report.IN_CM
    want = (86.010 * math.log10(gap)
            - 70.041 * math.log10(h_cm / report.IN_CM) + 36.76)
    assert report.navy_bodyfat(waist_cm, neck_cm, h_cm) == pytest.approx(want)


def test_navy_bodyfat_refuses_an_impossible_gap():
    assert report.navy_bodyfat(30.0, 40.0, 166.0) is None
    assert report.navy_bodyfat(None, 35.0, 166.0) is None


def test_composition_needs_both_sites_on_one_day():
    only_waist = {"keys": {"waist": [
        {"date": "2026-08-29T04:00:00.000Z", "value": "34in"}]}}
    assert report.composition(only_waist, 70.0) is None


def test_composition_splits_weight_into_fat_and_lean():
    keys = {"keys": {
        "waist": [{"date": "2026-08-29T04:00:00.000Z", "value": "34in"}],
        "neck": [{"date": "2026-08-29T04:00:00.000Z", "value": "13.875in"}],
    }}
    c = report.composition(keys, 69.7)
    assert c["fat_kg"] + c["lean_kg"] == pytest.approx(69.7, abs=0.1)
    assert c["lean_kg"] == pytest.approx(69.7 * (1 - c["bodyfat"] / 100), abs=0.1)
    assert c["noise"] > 0          # both sites feed the estimate's wobble


def two(site_a, a0, a1, site_b, b0, b1):
    def pair(v0, v1):
        return [{"date": "2026-08-22T04:00:00.000Z", "value": v0},
                {"date": "2026-08-29T04:00:00.000Z", "value": v1}]
    return {"keys": {site_a: pair(a0, a1), site_b: pair(b0, b1)}}


def test_decomposition_credits_the_side_that_moved():
    """Shoulders flat, waist in: the whole move belongs to the denominator."""
    m = two("shoulders", "45in", "45in", "waist", "34.25in", "34in")
    row = by_key(report.measurements(m)["ratios"])["shoulder_waist"]
    assert row["from_num"] == 0
    assert row["from_den"] > 0
    # the split reconstructs the change to first order
    assert row["from_num"] + row["from_den"] == pytest.approx(row["change"], abs=1e-3)


def test_decomposition_splits_when_both_move():
    m = two("shoulders", "45in", "45.5in", "waist", "34.25in", "34in")
    row = by_key(report.measurements(m)["ratios"])["shoulder_waist"]
    assert row["from_num"] > 0 and row["from_den"] > 0
    assert row["from_num"] > row["from_den"]      # half an inch of shoulder wins
    assert row["from_num"] + row["from_den"] == pytest.approx(row["change"], abs=1e-3)


def test_decomposition_signs_opposing_moves():
    """Shoulders shrinking while the waist shrinks: the terms fight."""
    m = two("shoulders", "45in", "44.5in", "waist", "34.25in", "34in")
    row = by_key(report.measurements(m)["ratios"])["shoulder_waist"]
    assert row["from_num"] < 0 < row["from_den"]


def test_denominator_leverage_is_the_ratio_itself():
    """(a/b^2) / (1/b) = a/b, exactly."""
    m = two("shoulders", "45in", "45in", "waist", "34.25in", "34in")
    row = by_key(report.measurements(m)["ratios"])["shoulder_waist"]
    first = row["series"][0]["r"]
    assert row["lever_den"] / row["lever_num"] == pytest.approx(first, abs=1e-3)


def test_a_constant_denominator_gives_the_numerator_everything():
    """Height never moves, so waist-to-height is all waist."""
    m = report.measurements(meas("waist", ("2026-08-22", "34.25in"),
                                 ("2026-08-29", "34in")))
    row = by_key(m["ratios"])["waist_height"]
    assert row["from_den"] == 0
    # change is stored at 3dp for display, the terms at 5dp, so compare loosely
    assert row["from_num"] == pytest.approx(row["change"], abs=1e-3)


# --------------------------------------------------------------- recovery

def _fitbit_days(start_iso, n, overrides=None):
    from datetime import date, timedelta
    d0 = date.fromisoformat(start_iso)
    overrides = overrides or {}
    hrv_pat = (60.0, 62.0, 64.0, 62.0)
    rhr_pat = (54, 55, 56, 55)
    temp_pat = (-0.05, 0.0, 0.05, 0.0)
    resp_pat = (14.0, 14.2, 14.4, 14.2)
    days = []
    for i in range(n):
        d = (d0 + timedelta(days=i)).isoformat()
        row = {
            "d": d,
            "hrv_ms": hrv_pat[i % 4],
            "rhr_bpm": rhr_pat[i % 4],
            "sleep_min": 440,
            "sleep_in_bed_min": 470,
            "sleep_efficiency": 93.6,
            "sleep_deep_min": 95,
            "sleep_rem_min": 105,
            "sleep_light_min": 240,
            "sleep_awake_min": 30,
            "sleep_start_ist": "23:30",
            "sleep_end_ist": "07:00",
            "sleep_mid_min": 195,
            "skin_temp_delta_c": temp_pat[i % 4],
            "resp_rate": resp_pat[i % 4],
            "spo2_pct": 97.5,
            "steps": 9500,
            "azm": 30,
            "total_kcal": 2400,
            "vo2_max": 47.0,
        }
        if i in overrides:
            row.update(overrides[i])
        days.append(row)
    return {"days": days}


def test_build_without_fitbit_is_backward_compatible():
    recs = [rec("2026-08-29 09:00:00", "  Bench Press / 3x8 60kg")]
    wts = {"values": [{"date": "2026-08-29T04:00:00Z", "value": "69.0kg"}]}
    rep = report.build(recs, wts, {}, {})
    assert rep["recovery"] is None
    assert "lnRMSSD & CV" not in {n["k"] for n in rep["notes"]}


def test_recovery_baseline_excludes_today_and_transitions_status():
    # Fewer than 7 prior days -> calibrating
    short = _fitbit_days("2026-11-01", 6)
    r_cal = report.recovery(short, [], [], None, [])
    assert r_cal["summary"]["status"] == "calibrating"
    assert r_cal["hrv"]["baseline_ready"] is False

    # 16 normal days (last day is 62 ms / 55 bpm, right on median) -> steady
    steady = _fitbit_days("2026-11-01", 16)
    r_ok = report.recovery(steady, [], [], None, [])
    assert r_ok["summary"]["status"] == "steady"
    assert r_ok["hrv"]["baseline_ready"] is True
    # Drop today's HRV sharply: baseline median must stay at ~62, not be pulled by today's 40
    strained = _fitbit_days("2026-11-01", 16, {15: {"hrv_ms": 40.0}})
    r_str = report.recovery(strained, [], [], None, [])
    assert r_str["hrv"]["base_med"] == pytest.approx(62.0, abs=0.5)
    assert r_str["hrv"]["z"] < -2.0
    assert r_str["summary"]["status"] == "strained"

    # Both HRV depressed AND RHR spiked -> watch
    watch = _fitbit_days("2026-11-01", 16, {15: {"hrv_ms": 40.0, "rhr_bpm": 62}})
    r_watch = report.recovery(watch, [], [], None, [])
    assert r_watch["summary"]["status"] == "watch"


def test_recovery_guardrails_flag_temp_and_spo2_anomalies():
    fb = _fitbit_days("2026-11-01", 16, {15: {"skin_temp_delta_c": 0.9, "spo2_pct": 94.2}})
    r = report.recovery(fb, [], [], None, [])
    assert r["guardrails"]["temp"]["flag"] == "bad"
    assert r["guardrails"]["spo2"]["flag"] == "warn"
    assert r["guardrails"]["resp"]["flag"] == "ok"
    assert r["summary"]["status"] == "watch"


def test_sleep_midpoint_sd_handles_midnight_crossing_without_wraparound():
    # Alternating 23:45 (-15 min) and 00:15 (+15 min) -> SD should be ~15-16 min, NOT 720 min
    overrides = {i: {"sleep_mid_min": -15 if i % 2 == 0 else 15} for i in range(14)}
    fb = _fitbit_days("2026-11-01", 14, overrides)
    r = report.recovery(fb, [], [], None, [])
    assert r["sleep"]["midpoint_sd_14d"] == pytest.approx(15.6, abs=0.5)


def test_recovery_enriches_recent_sessions_and_aligns_neat_and_load():
    recs = [
        rec("2026-11-09 09:00:00", "  Bench Press / 3x8 60kg"),
        rec("2026-11-16 09:00:00", "  Bench Press / 4x8 60kg"),
    ]
    wts = {"values": [
        {"date": "2026-11-09T04:00:00Z", "value": "70.0kg"},
        {"date": "2026-11-16T04:00:00Z", "value": "69.5kg"},
    ]}
    fb = _fitbit_days("2026-11-01", 20, {15: {"sleep_min": 465, "hrv_ms": 66.0, "rhr_bpm": 53}})
    rep = report.build(recs, wts, {}, {}, fitbit=fb)
    assert rep["recovery"] is not None
    assert "lnRMSSD & CV" in {n["k"] for n in rep["notes"]}
    # Session on 2026-11-16 (index 15 from Nov 1) gets rec context attached
    last_ses = rep["recent"][-1]
    assert last_ses["d"] == "2026-11-16"
    assert last_ses["rec"]["sleep_min"] == 465
    assert last_ses["rec"]["hrv_ms"] == 66.0
    assert last_ses["rec"]["rhr_bpm"] == 53
    # Weekly NEAT captures -0.5 kg/wk rate alongside 9500 steps/day on week of 2026-11-16
    wk_neat = {w["w"]: w for w in rep["recovery"]["neat"]["weekly_neat"]}
    assert wk_neat["2026-11-16"]["weight_rate_kg"] == pytest.approx(-0.5)
    assert wk_neat["2026-11-16"]["steps_avg"] == 9500
    # Weekly load captures sets alongside weekly HRV average
    wk_load = {w["w"]: w for w in rep["recovery"]["weekly_load"]}
    assert wk_load["2026-11-16"]["sets"] == 4
    assert wk_load["2026-11-16"]["hrv_avg"] is not None


def test_hrv_ln_rmssd_swc_and_four_quadrants():
    # 25 baseline days oscillating smoothly around ~62 ms (ln ~4.13, CV ~1-2%)
    base = _fitbit_days("2026-10-01", 25)
    r_adapt = report.recovery(base, [], [], None, [])
    assert r_adapt["hrv"]["quadrant"] == "adapting"
    assert r_adapt["hrv"]["swc_low_ms"] < r_adapt["hrv"]["s7_geo_ms"] < r_adapt["hrv"]["swc_high_ms"]

    # Acute-load: mean stays inside SWC, but 7d CV jumps sharply via alternating swings
    ov_acute = {19: {"hrv_ms": 48.0}, 20: {"hrv_ms": 80.0}, 21: {"hrv_ms": 49.0},
                22: {"hrv_ms": 79.0}, 23: {"hrv_ms": 50.0}, 24: {"hrv_ms": 77.0}}
    r_acute = report.recovery(_fitbit_days("2026-10-01", 25, ov_acute), [], [], None, [])
    assert r_acute["hrv"]["quadrant"] == "acute-load"

    # Overreaching: 7d lnRMSSD drops below SWC AND 7d CV spikes high
    ov_over = {19: {"hrv_ms": 38.0}, 20: {"hrv_ms": 58.0}, 21: {"hrv_ms": 36.0},
               22: {"hrv_ms": 55.0}, 23: {"hrv_ms": 35.0}, 24: {"hrv_ms": 54.0}}
    r_over = report.recovery(_fitbit_days("2026-10-01", 25, ov_over), [], [], None, [])
    assert r_over["hrv"]["quadrant"] == "overreaching"

    # Maladaptation: 7d lnRMSSD chronically below SWC AND flat/low CV (suppressed rigidity)
    ov_mal = {i: {"hrv_ms": 45.0} for i in range(18, 25)}
    r_mal = report.recovery(_fitbit_days("2026-10-01", 25, ov_mal), [], [], None, [])
    assert r_mal["hrv"]["quadrant"] == "maladaptation"


def test_autonomic_depth_dip_entropy_and_deep_hrv():
    # Baseline: RHR ~55, non_rem_hr ~48 (~12.7% dip), entropy ~3.00-3.10, deep HRV ~70
    ov = {
        i: {
            "non_rem_hr_bpm": 48,
            "hrv_entropy": (3.00, 3.05, 3.10, 3.05)[i % 4],
            "hrv_deep_ms": 70.0,
        }
        for i in range(16)
    }
    # Last day: poor dip (53 vs 55 -> 3.6% -> bad), sharp entropy drop (2.60 -> bad)
    ov[15] = {"non_rem_hr_bpm": 53, "hrv_entropy": 2.60, "hrv_deep_ms": 55.0}
    r = report.recovery(_fitbit_days("2026-11-01", 16, ov), [], [], None, [])
    ad = r["autonomic_depth"]
    assert ad["dip"]["latest"] == pytest.approx(3.6, abs=0.2)
    assert ad["dip"]["flag"] == "bad"
    assert ad["entropy"]["flag"] == "bad"
    assert ad["deep_hrv"]["vs_all_ms"] > 0

    # High entropy spike must NOT flag (low_only=True)
    ov[15]["hrv_entropy"] = 3.50
    r_hi = report.recovery(_fitbit_days("2026-11-01", 16, ov), [], [], None, [])
    assert r_hi["autonomic_depth"]["entropy"]["flag"] == "ok"


def test_sleep_regularity_index_scores_regular_vs_irregular_and_requires_pairs():
    # Identical 23:30 -> 07:00 every night across 10 days -> SRI == 100.0
    ov_reg = {i: {"sleep_asleep_spans": [[-30, 420]]} for i in range(10)}
    r_reg = report.recovery(_fitbit_days("2026-11-01", 10, ov_reg), [], [], None, [])
    assert r_reg["sleep"]["sri"]["latest"] == 100.0

    # Alternating bedtime by 3 hours every night -> materially lower SRI
    ov_irr = {i: {"sleep_asleep_spans": [[-30, 420] if i % 2 == 0 else [150, 600]]} for i in range(10)}
    r_irr = report.recovery(_fitbit_days("2026-11-01", 10, ov_irr), [], [], None, [])
    assert r_irr["sleep"]["sri"]["latest"] < 60.0

    # Fewer than 5 consecutive pairs -> None
    ov_short = {i: {"sleep_asleep_spans": [[-30, 420]]} for i in range(4)}
    r_short = report.recovery(_fitbit_days("2026-11-01", 4, ov_short), [], [], None, [])
    assert r_short["sleep"]["sri"] is None


def test_nadir_neat_and_cardio_matching():
    ov = {
        i: {
            "sleep_awakenings": 3,
            "sleep_hr_nadir_pct": 30.0 if i % 2 == 0 else 65.0,
            "sleep_hr_nadir_bpm": 50.0,
            "sleep_hr_first_half_bpm": 53.0,
            "sleep_hr_second_half_bpm": 55.0,
            "sleep_hr_curve": "hammock" if i % 2 == 0 else "downward",
            "azm_fat_burn": 20,
            "azm_cardio": 8,
            "azm_peak": 2,
            "active_light_min": 140,
            "active_mod_min": 30,
            "active_vig_min": 10,
            "steps": 10000 if i < 13 else 8000,
        }
        for i in range(20)
    }
    ov[15]["exercises"] = [
        {"type": "STRENGTH_TRAINING", "avg_hr": 118.0, "azm": 40, "kcal": 320, "duration_min": 60},
        {"type": "INCLINE_WALK", "avg_hr": 132.0, "azm": 18, "kcal": 180, "duration_min": 20, "distance_km": 1.8},
    ]
    recs = [rec("2026-11-16 09:00:00", "  Bench Press / 4x8 60kg")]
    wts = {"values": [{"date": "2026-11-16T04:00:00Z", "value": "69.5kg"}]}
    rep = report.build(recs, wts, {}, {}, fitbit=_fitbit_days("2026-11-01", 20, ov))
    r = rep["recovery"]
    # Nadir
    assert r["sleep"]["nadir"]["early_share_14d"] == 50.0
    assert r["sleep"]["nadir"]["curve_counts_14d"]["hammock"] == 7
    assert r["sleep"]["awakenings_s7"] == 3.0
    # NEAT drift (8000 vs ~9300 avg28 -> negative drift), AZM zones, waking sedentary
    assert r["neat"]["drift_pct"] < -10.0
    assert r["neat"]["azm_zones_7d"] == {"fat_burn": 140, "cardio": 56, "peak": 14}
    assert r["neat"]["active_min_7d"]["sedentary_waking"] == 1440 - 470 - 180
    assert r["neat"]["kcal"]["s7"] == 2400
    # Cardio + recent session enrichment
    assert r["cardio"]["strength"]["mean_hr"] == 118.0
    assert r["cardio"]["finishers"]["mean_km"] == 1.8
    assert r["cardio"]["finishers"]["series"][0]["hr_per_kmh"] == pytest.approx(132.0 / 5.4, abs=0.2)
    ses_rec = rep["recent"][-1]["rec"]
    assert ses_rec["session_hr"] == 118.0
    assert ses_rec["session_azm"] == 40
    assert ses_rec["finisher_hr"] == 132.0
    assert ses_rec["finisher_km"] == 1.8


# ------------------------------------------------------- regime & momentum

def _wt_series(start_iso, n_days, start_kg, kg_per_wk, skip=()):
    from datetime import date, timedelta
    d0 = date.fromisoformat(start_iso)
    out = []
    for i in range(n_days):
        if i in skip:
            continue
        d = (d0 + timedelta(days=i)).isoformat()
        kg = round(start_kg + kg_per_wk * (i / 7.0), 2)
        out.append({"d": d, "kg": kg})
    return out


def test_detect_regime_identifies_cut_maintain_gain_and_sparse_provisional():
    # Steady cut (-0.45 kg/wk) even with a 4-day travel gap in the middle
    cut_s = _wt_series("2026-11-01", 28, 70.0, -0.45, skip=(12, 13, 14, 15))
    r_cut = report.detect_regime(cut_s, report.goal_block(cut_s))
    assert r_cut["mode"] == "cut"
    assert r_cut["pace_status"] == "on-track"
    assert r_cut["confidence"] == "high"
    assert r_cut["rate_kg_wk"] == pytest.approx(-0.45, abs=0.03)

    # Aggressive cut (< -0.70 kg/wk)
    fast_cut = _wt_series("2026-11-01", 28, 70.0, -0.95)
    r_fast = report.detect_regime(fast_cut, report.goal_block(fast_cut))
    assert r_fast["mode"] == "cut"
    assert r_fast["pace_status"] == "aggressive"

    # Maintain (within ±0.15 kg/wk)
    maint_s = _wt_series("2026-11-01", 28, 66.0, 0.03)
    r_maint = report.detect_regime(maint_s, report.goal_block(maint_s))
    assert r_maint["mode"] == "maintain"
    assert r_maint["pace_status"] == "stable"
    assert r_maint["confidence"] == "high"

    # Controlled lean gain (+0.25 kg/wk)
    gain_s = _wt_series("2026-11-01", 28, 66.0, 0.25)
    r_gain = report.detect_regime(gain_s, report.goal_block(gain_s))
    assert r_gain["mode"] == "gain"
    assert r_gain["pace_status"] == "on-track"
    assert r_gain["confidence"] == "high"

    # Aggressive bulk (> +0.35 kg/wk)
    dirty_s = _wt_series("2026-11-01", 28, 66.0, 0.55)
    assert report.detect_regime(dirty_s, report.goal_block(dirty_s))["pace_status"] == "aggressive"

    # Sparse (<3 readings over <7 days) -> provisional calibrating
    sparse = [{"d": "2026-11-01", "kg": 70.0}, {"d": "2026-11-04", "kg": 69.2}]
    r_sp = report.detect_regime(sparse, report.goal_block(sparse))
    assert r_sp["provisional"] is True
    assert r_sp["pace_status"] == "calibrating"
    assert report.detect_regime([], None) is None


def test_momentum_highlights_surfaces_verified_wins_and_respects_noise_floors():
    cut_s = _wt_series("2026-11-01", 28, 70.0, -0.45)
    goal = report.goal_block(cut_s)
    reg = report.detect_regime(cut_s, goal)

    # Real waist drop (-0.50 in > 0.25 in noise) vs flat waist (-0.10 in inside noise)
    meas_drop = report.measurements(meas("waist", ("2026-11-10", "34.0in"), ("2026-11-28", "33.5in")))
    meas_flat = report.measurements(meas("waist", ("2026-11-10", "34.0in"), ("2026-11-28", "33.9in")))

    # Strong recovery + sleep + NEAT signals
    ov = {
        i: {
            "hrv_ms": 60.0 + (i % 4),
            "rhr_bpm": 56 if i < 20 else 53,
            "non_rem_hr_bpm": 48 if i < 20 else 46,
            "sleep_min": 470,
            "sleep_efficiency": 95.0,
            "sleep_asleep_spans": [[-30, 440]],
            "steps": 9500,
            "azm": 40,
            "azm_fat_burn": 25,
            "azm_cardio": 12,
            "azm_peak": 3,
        }
        for i in range(28)
    }
    rec = report.recovery(_fitbit_days("2026-11-01", 28, ov), [], cut_s, None, [])
    watch = [
        {"name": "Incline Press", "now": 95.0, "base": 90.0, "delta_pct": 5.6, "days": 4},
        {"name": "Pull Up", "now": 88.0, "base": 88.0, "delta_pct": 0.0, "days": 4},
        {"name": "Romanian Deadlift", "now": 130.0, "base": 131.0, "delta_pct": -0.8, "days": 4},
    ]

    mom_drop = report.momentum_highlights(reg, goal, meas_drop, None, None, watch, [], None, rec)
    win_ids = {w["id"] for w in mom_drop["all_wins"]}
    assert "waist-drop" in win_ids
    assert "weight-cut-drop" in win_ids
    assert "rhr-drop" in win_ids
    assert "sleep-sri" in win_ids
    assert "strength-pr" in win_ids
    assert "strength-holding-cut" in win_ids
    # Diversity cap: <= 6 top wins, at most 2 per domain
    assert len(mom_drop["wins"]) <= 6
    from collections import Counter
    counts = Counter(w["domain"] for w in mom_drop["wins"])
    assert max(counts.values()) <= 2

    # Flat waist move inside ±0.25 in noise floor MUST NOT generate a waist-drop win
    mom_flat = report.momentum_highlights(reg, goal, meas_flat, None, None, watch, [], None, rec)
    assert "waist-drop" not in {w["id"] for w in mom_flat["all_wins"]}


def test_momentum_attention_flags_genuine_watch_cues():
    # Steady baseline -> empty attention list
    maint_s = _wt_series("2026-11-01", 28, 66.0, 0.0)
    goal_ok = report.goal_block(maint_s)
    reg_ok = report.detect_regime(maint_s, goal_ok)
    ov_ok = {i: {"sleep_min": 450, "sleep_asleep_spans": [[-30, 420]], "steps": 9000} for i in range(25)}
    rec_ok = report.recovery(_fitbit_days("2026-11-01", 25, ov_ok), [], maint_s, None, [])
    mom_ok = report.momentum_highlights(reg_ok, goal_ok, None, None, None, [], [], None, rec_ok)
    assert mom_ok["attention"] == []

    # Aggressive cut + bad temp guardrail + overreaching HRV + NEAT drop <= -10%
    fast_s = _wt_series("2026-11-01", 28, 70.0, -0.95)
    reg_fast = report.detect_regime(fast_s, report.goal_block(fast_s))
    ov_bad = {i: {"steps": 10000 if i < 18 else 7500, "sleep_min": 440} for i in range(25)}
    for i, val in zip(range(19, 25), (38.0, 58.0, 36.0, 55.0, 35.0, 54.0)):
        ov_bad[i]["hrv_ms"] = val
    ov_bad[24]["skin_temp_delta_c"] = 0.95
    rec_bad = report.recovery(_fitbit_days("2026-11-01", 25, ov_bad), [], fast_s, None, [])
    mom_bad = report.momentum_highlights(reg_fast, report.goal_block(fast_s), None, None, None, [], [], None, rec_bad)
    titles = " | ".join(a["title"] for a in mom_bad["attention"])
    assert "Cut running aggressive" in titles
    assert "Skin temp" in titles
    assert "overreaching" in titles
    assert "Daily movement dropping" in titles


def test_detect_regime_carries_forward_weight_to_cron_date():
    from datetime import date
    # Cut ends on 2026-10-26 at ~68.4 kg; 46 days later (2026-12-11) with no new weigh-ins,
    # carrying forward the last weight yields steady Maintain (0.0 kg/wk, assumed)
    s = _wt_series("2026-10-01", 26, 70.0, -0.45)
    goal = report.goal_block(s)
    reg_far = report.detect_regime(s, goal, now=date(2026, 12, 11))
    assert reg_far["mode"] == "maintain"
    assert reg_far["rate_kg_wk"] == 0.0
    assert reg_far["carried_forward"] is True
    assert reg_far["carried_days"] == 46
    assert reg_far["confidence"] == "assumed"
    assert reg_far["provisional"] is False
    assert "held from 26 Oct" in reg_far["summary"]
    # Carried-forward flat days must NOT fabricate a weight-maintain-steady Momentum win
    mom = report.momentum_highlights(reg_far, goal, None, None, None, [], [], None, None, now=date(2026, 12, 11))
    assert "weight-maintain-steady" not in {w["id"] for w in mom["all_wins"]}

    # Only 3 days after the cut ends (2026-10-29) -> still Cut
    reg_near = report.detect_regime(s, goal, now=date(2026, 10, 29))
    assert reg_near["mode"] == "cut"
    assert reg_near["carried_days"] == 3


def test_recovery_verdict_translates_autonomic_state_to_plain_english():
    # Adapting HRV (24 days ends on median 62 ms) + lower RHR -> push ("Ready to push")
    ov_push = {i: {"rhr_bpm": 56 if i < 17 else 54} for i in range(24)}
    r_push = report.recovery(_fitbit_days("2026-10-01", 24, ov_push), [], [], None, [])
    assert r_push["summary"]["verdict"]["level"] == "push"
    assert "Ready to push" in r_push["summary"]["verdict"]["title"]

    # Acute-load (high CV swings) -> easy ("Manage training load")
    ov_easy = {19: {"hrv_ms": 48.0}, 20: {"hrv_ms": 80.0}, 21: {"hrv_ms": 49.0},
               22: {"hrv_ms": 79.0}, 23: {"hrv_ms": 50.0}, 24: {"hrv_ms": 77.0}}
    r_easy = report.recovery(_fitbit_days("2026-10-01", 25, ov_easy), [], [], None, [])
    assert r_easy["summary"]["verdict"]["level"] == "easy"

    # Maladaptation (chronically depressed + flat CV) -> recover ("Prioritize recovery")
    ov_rec = {i: {"hrv_ms": 45.0} for i in range(18, 25)}
    r_rec = report.recovery(_fitbit_days("2026-10-01", 25, ov_rec), [], [], None, [])
    assert r_rec["summary"]["verdict"]["level"] == "recover"


def test_momentum_downranks_and_dates_stale_tape_wins():
    from datetime import date
    maint_s = _wt_series("2026-11-15", 26, 68.8, 0.0)
    goal = report.goal_block(maint_s)
    now_d = date(2026, 12, 11)
    reg = report.detect_regime(maint_s, goal, now=now_d)
    # 89-day-old tape drop (2026-09-13) alongside fresh HRV/RHR/Sleep wins
    old_meas = report.measurements(meas("waist", ("2026-09-03", "34.0in"), ("2026-09-13", "33.0in")))
    ov = {
        i: {
            "hrv_ms": 60.0 + (i % 4),
            "rhr_bpm": 56 if i < 20 else 53,
            "sleep_min": 470,
            "sleep_efficiency": 95.0,
            "sleep_asleep_spans": [[-30, 440]],
        }
        for i in range(25)
    }
    rec = report.recovery(_fitbit_days("2026-11-17", 25, ov), [], maint_s, None, [])
    mom = report.momentum_highlights(reg, goal, old_meas, None, None, [], [], None, rec, now=now_d)
    ids = [w["id"] for w in mom["all_wins"]]
    assert "waist-drop" in ids and "rhr-drop" in ids and "sleep-sri" in ids
    # Fresh RHR & Sleep wins must rank strictly ahead of 89-day-old waist drop
    assert ids.index("rhr-drop") < ids.index("waist-drop")
    assert ids.index("sleep-sri") < ids.index("waist-drop")
    waist_win = next(w for w in mom["all_wins"] if w["id"] == "waist-drop")
    assert "as of 13 Sep" in waist_win["detail"]


def test_directional_z_scores_and_score10_sign_conventions():
    # 21 baseline days with mild variance, followed by 7 stronger recovery days:
    # higher HRV, lower RHR, steadier (lower) HRV CV, deeper HR dip, higher entropy,
    # cooler/normal temp, lower resp rate, higher SpO2, longer sleep, more steps.
    ov = {}
    for i in range(28):
        if i < 21:
            # Oscillating baseline so prior 28d SD > 0 for every metric
            w = (i % 3) - 1  # -1, 0, +1
            ov[i] = {
                "hrv_ms": 55.0 + w * 4.0,
                "rhr_bpm": 64.0 + w * 1.5,
                "non_rem_hr_bpm": 57.5 + w * 1.0,
                "hrv_entropy": 3.00 + w * 0.12,
                "skin_temp_delta_c": 0.05 * w,
                "resp_rate": 14.2 + w * 0.4,
                "spo2_pct": 97.2 + w * 0.4,
                "sleep_min": 440 + w * 25,
                "steps": 7000 + w * 800,
            }
        else:
            # 7 strong, steady recovery days
            ov[i] = {
                "hrv_ms": 66.0,
                "rhr_bpm": 60.5,
                "non_rem_hr_bpm": 51.0,
                "hrv_entropy": 3.32,
                "skin_temp_delta_c": 0.01,
                "resp_rate": 13.85,
                "spo2_pct": 98.4,
                "sleep_min": 495,
                "steps": 9200,
            }
    rec = report.recovery(_fitbit_days("2026-10-01", 28, ov), [], [], None, [])

    # All directional good_z values must be positive on a genuinely better week
    assert rec["hrv"]["ln_s7_z"] is not None and rec["hrv"]["good_z"] > 1.0
    assert rec["hrv"]["tier"] == "great"
    assert rec["hrv"]["score10"] >= 8.0
    assert rec["hrv"]["series"][-1]["ln_s7_z"] == rec["hrv"]["ln_s7_z"]

    # Resting HR lowered -> flipped to positive good_z
    assert rec["rhr"]["s7_z"] < -1.0
    assert rec["rhr"]["good_z"] > 1.0
    assert rec["rhr"]["tier"] == "great"
    assert rec["rhr"]["series"][-1]["s7_good_z"] == rec["rhr"]["good_z"]

    # Lower HRV CV (steadier rhythm) -> flipped to positive good_z
    assert rec["hrv"]["cv_score"]["good_z"] > 0.5

    # Higher dip & entropy -> positive good_z
    assert rec["autonomic_depth"]["dip"]["good_z"] > 0.5
    assert rec["autonomic_depth"]["entropy"]["good_z"] > 0.5

    # Guardrails: resp lowered (+), spo2 higher (+), temp near 0 (~0 / normal)
    assert rec["guardrails"]["resp"]["good_z"] > 0.5
    assert rec["guardrails"]["spo2"]["good_z"] > 0.5
    assert -0.5 < rec["guardrails"]["temp"]["good_z"] <= 0.0

    # Sleep & steps improved -> positive good_z
    assert rec["sleep"]["good_z"] > 0.5
    assert rec["neat"]["steps"]["good_z"] > 0.5

    # Transparent composite reflects strong positive mean
    comp = rec["summary"]["composite"]
    assert comp["good_z"] >= 1.0
    assert comp["tier"] == "great"
    assert comp["score10"] == round(min(10.0, max(0.0, 6.0 + 2.0 * comp["good_z"])), 1)
    assert comp["n"] == 5 and comp["capped_by"] is None


def test_composite_recovery_caps_on_guardrail_and_maladaptation():
    # 1. Fever guardrail (skin_temp_delta_c = +1.1°C -> flag == "bad") must cap composite <= -1.2
    ov_fever = {i: {"hrv_ms": 62.0 + (i % 3), "rhr_bpm": 62.0 - (i % 2) * 0.5, "skin_temp_delta_c": 0.05 * (i % 2)}
                for i in range(24)}
    ov_fever[23]["skin_temp_delta_c"] = 1.1
    rec_fever = report.recovery(_fitbit_days("2026-10-01", 24, ov_fever), [], [], None, [])
    assert rec_fever["guardrails"]["temp"]["flag"] == "bad"
    assert rec_fever["guardrails"]["temp"]["good_z"] <= -1.5
    assert rec_fever["summary"]["composite"]["good_z"] <= -1.2
    assert rec_fever["summary"]["composite"]["capped_by"] == "guardrail"

    # 2. Plews maladaptation (HRV dropped below SWC + collapsed flat CV) must invert cv_score negative & cap composite
    ov_mal = {}
    for i in range(28):
        if i < 21:
            ov_mal[i] = {"hrv_ms": 60.0 + ((i % 3) - 1) * 6.0, "rhr_bpm": 62.0 + (i % 2) * 1.5}
        else:
            # Keep RHR artificially strong so unweighted mean would be > -1.0 without the maladaptation cap
            ov_mal[i] = {"hrv_ms": 53.0, "rhr_bpm": 57.0}
    rec_mal = report.recovery(_fitbit_days("2026-10-01", 28, ov_mal), [], [], None, [])
    assert rec_mal["hrv"]["quadrant"] == "maladaptation"
    assert rec_mal["hrv"]["cv_score"]["good_z"] <= 0.0
    assert rec_mal["summary"]["composite"]["good_z"] <= -1.0
    assert rec_mal["summary"]["composite"]["capped_by"] == "maladaptation"


def test_recovery_ignores_non_finite_nan_values_for_strict_json():
    import json
    ov = {
        3: {"skin_temp_delta_c": float("nan"), "hrv_ms": "NaN"},
        5: {"resp_rate": float("inf"), "spo2_pct": float("-inf")},
    }
    rec = report.recovery(_fitbit_days("2026-10-01", 20, ov), [], [], None, [])
    # Strict JSON serialization must succeed with zero NaN/Infinity tokens
    raw = json.dumps(rec, allow_nan=False)
    assert "NaN" not in raw and "Infinity" not in raw


def test_recovery_excludes_incomplete_today_cumulative_rollups_but_keeps_overnight():
    # 14 days ending 2026-12-14: days 0..12 have 8000 steps / 2500 kcal;
    # day 13 (today, 2026-12-14) was fetched at 11:45 IST (06:15Z) with morning-only 350 steps / 650 kcal
    # and completed overnight sleep (490m) + HRV (65ms).
    ov = {
        i: {"steps": 8000, "total_kcal": 2500, "azm": 30, "hrv_ms": 60.0, "sleep_min": 460}
        for i in range(13)
    }
    ov[13] = {"steps": 350, "total_kcal": 650, "azm": 0, "hrv_ms": 65.0, "sleep_min": 490}

    fb_morning = _fitbit_days("2026-12-01", 14, ov)
    fb_morning["updated_at"] = "2026-12-14T06:15:00+00:00"  # 11:45 IST (< 22:00 IST)
    rec_am = report.recovery(fb_morning, [], [], None, [])

    # Cumulative rollups exclude partial today -> no artificial drop from 8000 / 2500
    assert rec_am["neat"]["steps"]["d"] == "2026-12-13"
    assert rec_am["neat"]["steps"]["s7"] == 8000
    assert rec_am["neat"]["kcal"]["s7"] == 2500
    assert rec_am["neat"]["azm_7d"] == 210  # 7 complete days * 30
    # Overnight metrics still include today (2026-12-14)
    assert rec_am["hrv"]["latest"]["d"] == "2026-12-14"
    assert rec_am["sleep"]["latest"]["d"] == "2026-12-14"
    assert rec_am["sleep"]["latest"]["total"] == 490

    # At 22:45 IST (17:15Z >= 22:00 IST), today IS included in cumulative rollups
    fb_night = _fitbit_days("2026-12-01", 14, ov)
    fb_night["updated_at"] = "2026-12-14T17:15:00+00:00"  # 22:45 IST
    rec_pm = report.recovery(fb_night, [], [], None, [])
    assert rec_pm["neat"]["steps"]["d"] == "2026-12-14"
    assert rec_pm["neat"]["steps"]["s7"] < 8000


def test_sleep_goal_is_8h_across_recovery_and_momentum():
    maint_s = _wt_series("2026-11-01", 28, 66.0, 0.0)
    goal_ok = report.goal_block(maint_s)
    reg_ok = report.detect_regime(maint_s, goal_ok)

    # 1. >= 8h (485m) triggers "Strong sleep volume" win & exposes goal_min == 480
    ov_8h = {i: {"sleep_min": 485, "sleep_efficiency": 92.0} for i in range(14)}
    rec_8h = report.recovery(_fitbit_days("2026-11-01", 14, ov_8h), [], maint_s, None, [])
    assert rec_8h["sleep"]["goal_min"] == 480
    mom_8h = report.momentum_highlights(reg_ok, goal_ok, None, None, None, [], [], None, rec_8h)
    assert "sleep-volume" in {w["id"] for w in mom_8h["all_wins"]}
    assert not any(a["title"] == "Sleep debt accumulating" for a in mom_8h["attention"])

    # 2. 7h 30m (450m) is neither a win nor a debt alert
    ov_mid = {i: {"sleep_min": 450, "sleep_efficiency": 92.0} for i in range(14)}
    rec_mid = report.recovery(_fitbit_days("2026-11-01", 14, ov_mid), [], maint_s, None, [])
    mom_mid = report.momentum_highlights(reg_ok, goal_ok, None, None, None, [], [], None, rec_mid)
    assert "sleep-volume" not in {w["id"] for w in mom_mid["all_wins"]}
    assert not any(a["title"] == "Sleep debt accumulating" for a in mom_mid["attention"])

    # 3. < 7h (405m, >1h below 8h goal) triggers "Sleep debt accumulating" attention
    ov_low = {i: {"sleep_min": 405, "sleep_efficiency": 92.0} for i in range(14)}
    rec_low = report.recovery(_fitbit_days("2026-11-01", 14, ov_low), [], maint_s, None, [])
    mom_low = report.momentum_highlights(reg_ok, goal_ok, None, None, None, [], [], None, rec_low)
    assert any(a["title"] == "Sleep debt accumulating" for a in mom_low["attention"])

    # 4. Sleep-stratified lifting split benchmarks at 480m (<8h vs >=8h)
    sess = sessions(
        rec("2026-11-01 09:00:00", "  Bench Press / 3x8 60kg"),
        rec("2026-11-02 09:00:00", "  Bench Press / 3x8 60kg"),
        rec("2026-11-03 09:00:00", "  Bench Press / 3x8 60kg"),
        rec("2026-11-04 09:00:00", "  Bench Press / 4x8 60kg"),
        rec("2026-11-05 09:00:00", "  Bench Press / 4x8 60kg"),
        rec("2026-11-06 09:00:00", "  Bench Press / 4x8 60kg"),
    )
    ov_sp = {0: {"sleep_min": 450}, 1: {"sleep_min": 460}, 2: {"sleep_min": 470},
             3: {"sleep_min": 480}, 4: {"sleep_min": 495}, 5: {"sleep_min": 510}}
    rec_sp = report.recovery(_fitbit_days("2026-11-01", 6, ov_sp), sess, maint_s, None, [])
    assert rec_sp["sleep_split"]["threshold_min"] == 480
    assert rec_sp["sleep_split"]["under"]["sessions"] == 3
    assert rec_sp["sleep_split"]["at_or_over"]["sessions"] == 3
