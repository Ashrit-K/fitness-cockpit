from datetime import date

import pytest

import fetch_fitbit


def test_date_chunks_respects_14d_and_90d_caps():
    chunks_14 = list(fetch_fitbit.date_chunks(date(2026, 1, 1), date(2026, 1, 30), 14))
    assert chunks_14 == [
        (date(2026, 1, 1), date(2026, 1, 14)),
        (date(2026, 1, 15), date(2026, 1, 28)),
        (date(2026, 1, 29), date(2026, 1, 30)),
    ]
    for a, b in chunks_14:
        assert (b - a).days + 1 <= 14

    chunks_90 = list(fetch_fitbit.date_chunks(date(2026, 1, 1), date(2026, 4, 30), 90))
    assert len(chunks_90) == 2
    assert chunks_90[0] == (date(2026, 1, 1), date(2026, 3, 31))
    assert chunks_90[1] == (date(2026, 4, 1), date(2026, 4, 30))


def test_parse_hrv_rhr_temp_resp_spo2():
    hrv = fetch_fitbit.parse_hrv([
        {
            "dailyHeartRateVariability": {
                "date": {"year": 2026, "month": 12, "day": 9},
                "averageHeartRateVariabilityMilliseconds": 64.256,
                "deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds": 71.1,
                "nonRemHeartRateBeatsPerMinute": "52",
            }
        }
    ])
    assert hrv["2026-12-09"] == {"hrv_ms": 64.26, "hrv_deep_ms": 71.1, "non_rem_hr_bpm": 52}

    rhr = fetch_fitbit.parse_rhr([
        {"dailyRestingHeartRate": {"date": {"year": 2026, "month": 12, "day": 9}, "beatsPerMinute": 54}}
    ])
    assert rhr["2026-12-09"] == {"rhr_bpm": 54}

    temp = fetch_fitbit.parse_temp([
        {
            "dailySleepTemperatureDerivations": {
                "date": {"year": 2026, "month": 12, "day": 9},
                "nightlyTemperatureCelsius": 34.45,
                "baselineTemperatureCelsius": 34.10,
            }
        }
    ])
    assert temp["2026-12-09"] == {
        "skin_temp_c": 34.45,
        "skin_temp_base_c": 34.1,
        "skin_temp_delta_c": 0.35,
    }

    resp = fetch_fitbit.parse_resp([
        {"dailyRespiratoryRate": {"date": {"year": 2026, "month": 12, "day": 9}, "breathsPerMinute": 14.35}}
    ])
    assert resp["2026-12-09"] == {"resp_rate": 14.35}

    spo2 = fetch_fitbit.parse_spo2([
        {"dailyOxygenSaturation": {"date": {"year": 2026, "month": 12, "day": 9}, "averagePercentage": 97.6}}
    ])
    assert spo2["2026-12-09"] == {"spo2_pct": 97.6}


def test_parse_sleep_ist_bucketing_stages_main_preference_and_midpoint():
    # Night 1: 23:30 IST (18:00Z Dec 8) -> 07:00 IST (01:30Z Dec 9), main sleep.
    # Midpoint = 03:15 IST -> +195 min from Dec 9 00:00 IST.
    # Plus an afternoon nap on Dec 9 that is NOT mainSleep (must lose to main sleep).
    pts = [
        {
            "sleep": {
                "interval": {
                    "startTime": "2026-12-09T09:00:00Z",
                    "endTime": "2026-12-09T09:45:00Z",
                },
                "summary": {"minutesAsleep": "40", "minutesInSleepPeriod": "45"},
                "metadata": {"mainSleep": False},
            }
        },
        {
            "sleep": {
                "interval": {
                    "startTime": "2026-12-08T18:00:00Z",
                    "endTime": "2026-12-09T01:30:00Z",
                },
                "summary": {
                    "minutesAsleep": "420",
                    "minutesInSleepPeriod": "450",
                    "minutesAwake": "30",
                    "stagesSummary": [
                        {"type": "DEEP", "minutes": "90"},
                        {"type": "REM", "minutes": "110"},
                        {"type": "LIGHT", "minutes": "220"},
                        {"type": "AWAKE", "minutes": "30"},
                    ],
                },
                "metadata": {"main": True},
            }
        },
    ]
    out = fetch_fitbit.parse_sleep(pts)
    assert list(out.keys()) == ["2026-12-09"]
    rec = out["2026-12-09"]
    assert rec["sleep_min"] == 420
    assert rec["sleep_in_bed_min"] == 450
    assert rec["sleep_efficiency"] == pytest.approx(93.3, abs=0.1)
    assert rec["sleep_deep_min"] == 90
    assert rec["sleep_rem_min"] == 110
    assert rec["sleep_light_min"] == 220
    assert rec["sleep_awake_min"] == 30
    assert rec["sleep_start_ist"] == "23:30"
    assert rec["sleep_end_ist"] == "07:00"
    assert rec["sleep_mid_min"] == 195


def test_parse_rollup_omits_unworn_and_keeps_explicit_zero():
    pts = [
        {"civilStartTime": {"date": {"year": 2026, "month": 12, "day": 7}, "time": {}}},  # unworn
        {"civilStartTime": {"date": {"year": 2026, "month": 12, "day": 8}, "time": {}}, "steps": {"countSum": "0"}},
        {"civilStartTime": {"date": {"year": 2026, "month": 12, "day": 9}, "time": {}}, "steps": {"countSum": "11250"}},
    ]
    steps = fetch_fitbit.parse_rollup(pts, "steps")
    assert "2026-12-07" not in steps
    assert steps["2026-12-08"] == {"steps": 0}
    assert steps["2026-12-09"] == {"steps": 11250}

    azm = fetch_fitbit.parse_rollup(
        [
            {
                "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 9}, "time": {}},
                "activeZoneMinutes": {
                    "sumInFatBurnHeartZone": "66",
                    "sumInCardioHeartZone": "50",
                    "sumInPeakHeartZone": "0",
                },
            }
        ],
        "active-zone-minutes",
    )
    assert azm["2026-12-09"] == {"azm": 116}

    kcal = fetch_fitbit.parse_rollup(
        [
            {
                "civilStartTime": {"date": {"year": 2026, "month": 12, "day": 9}, "time": {}},
                "totalCalories": {"kcalSum": 2046.80047},
            }
        ],
        "total-calories",
    )
    assert kcal["2026-12-09"] == {"total_kcal": 2047}


def test_parse_vo2_and_v4_query_helpers():
    vo2 = fetch_fitbit.parse_vo2([
        {"dailyVo2Max": {"date": {"year": 2026, "month": 12, "day": 9}, "vo2Max": 47.84}}
    ])
    assert vo2["2026-12-09"] == {"vo2_max": 47.8}

    assert fetch_fitbit._civil_dt(date(2026, 12, 9)) == {
        "date": {"year": 2026, "month": 12, "day": 9},
        "time": {"hours": 0},
    }
    assert fetch_fitbit._daily_filter("daily_resting_heart_rate", date(2026, 12, 1), date(2026, 12, 10)) == (
        'daily_resting_heart_rate.date >= "2026-12-01" AND '
        'daily_resting_heart_rate.date < "2026-12-11"'
    )
    sf = fetch_fitbit._sleep_filter(date(2026, 12, 1), date(2026, 12, 10))
    assert "sleep.interval.end_time >=" in sf
    assert "sleep.interval.end_time <" in sf
    assert "<=" not in sf


def test_merge_days_preserves_history_and_updates_recheck_window():
    existing = [
        {"d": "2026-11-01", "steps": 9000, "hrv_ms": 60.0},
        {"d": "2026-12-08", "steps": 7500, "hrv_ms": 58.0},
    ]
    incoming = {
        "2026-12-08": {"steps": 8200},  # updated value on rechecked day, keeps old hrv_ms
        "2026-12-09": {"steps": 10100, "hrv_ms": 63.5},
    }
    merged = fetch_fitbit.merge_days(existing, incoming)
    assert [r["d"] for r in merged] == ["2026-11-01", "2026-12-08", "2026-12-09"]
    assert merged[0] == {"d": "2026-11-01", "steps": 9000, "hrv_ms": 60.0}
    assert merged[1] == {"d": "2026-12-08", "steps": 8200, "hrv_ms": 58.0}
    assert merged[2] == {"d": "2026-12-09", "steps": 10100, "hrv_ms": 63.5}
