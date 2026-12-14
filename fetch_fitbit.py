"""Incrementally pull Fitbit Air daily health metrics from Google Health API v4.

Reads OAuth credentials from environment variables (GitHub Actions) or from
`.google_health_tokens.json` (created locally by `scripts/auth_google_health.py`),
fetches daily recovery, sleep, temperature, SpO2, respiratory rate, steps, active
zone minutes, calories, and VO2 max into `fitbit.json`.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT_DEFAULT = ROOT / "fitbit.json"
TOKENS_PATH = ROOT / ".google_health_tokens.json"

BASE_URL = "https://health.googleapis.com/v4/users/me/dataTypes"
TOKEN_URL = "https://oauth2.googleapis.com/token"

IST = timedelta(hours=5, minutes=30)
IST_TZ = timezone(IST)

DEFAULT_BACKFILL_DAYS = 120
RECHECK_DAYS = 7
NADIR_BACKFILL_DAYS = 30
SCHEMA_VERSION = 2

ROLLUP_CHUNKS = {
    "steps": 90,
    "active-zone-minutes": 14,
    "total-calories": 14,
    "active-minutes": 14,
}


# --------------------------------------------------------------- pure helpers

def date_chunks(start_date: date, end_date: date, max_days: int):
    """Yield inclusive (chunk_start, chunk_end) date spans of at most `max_days` days."""
    if max_days <= 0:
        raise ValueError("max_days must be positive")
    if start_date > end_date:
        return
    cur = start_date
    step = timedelta(days=max_days - 1)
    while cur <= end_date:
        nxt = min(cur + step, end_date)
        yield (cur, nxt)
        cur = nxt + timedelta(days=1)


def _civil_date_iso(obj) -> str | None:
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("date"), dict):
        obj = obj["date"]
    try:
        y, m, d = int(obj["year"]), int(obj["month"]), int(obj["day"])
        return date(y, m, d).isoformat()
    except (KeyError, TypeError, ValueError):
        return None


def _civil_dt(d: date) -> dict:
    return {
        "date": {"year": d.year, "month": d.month, "day": d.day},
        "time": {"hours": 0},
    }


def _to_int(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _to_float(val, ndigits=None):
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return round(f, ndigits) if ndigits is not None else f


def _parse_iso(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None


# --------------------------------------------------------------- parsers

def parse_hrv(points: list[dict]) -> dict[str, dict]:
    out = {}
    for pt in points or []:
        block = pt.get("dailyHeartRateVariability") or {}
        day = _civil_date_iso(block.get("date"))
        if not day:
            continue
        rec = {}
        hrv = _to_float(block.get("averageHeartRateVariabilityMilliseconds"), 2)
        if hrv is not None:
            rec["hrv_ms"] = hrv
        deep = _to_float(
            block.get("deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds"), 2
        )
        if deep is not None:
            rec["hrv_deep_ms"] = deep
        nrem = _to_int(block.get("nonRemHeartRateBeatsPerMinute"))
        if nrem is not None:
            rec["non_rem_hr_bpm"] = nrem
        ent = _to_float(block.get("entropy"), 3)
        if ent is not None:
            rec["hrv_entropy"] = ent
        if rec:
            out.setdefault(day, {}).update(rec)
    return out


def parse_rhr(points: list[dict]) -> dict[str, dict]:
    out = {}
    for pt in points or []:
        block = pt.get("dailyRestingHeartRate") or {}
        day = _civil_date_iso(block.get("date"))
        bpm = _to_int(block.get("beatsPerMinute"))
        if day and bpm is not None:
            out.setdefault(day, {})["rhr_bpm"] = bpm
    return out


def parse_temp(points: list[dict]) -> dict[str, dict]:
    out = {}
    for pt in points or []:
        block = pt.get("dailySleepTemperatureDerivations") or {}
        day = _civil_date_iso(block.get("date"))
        if not day:
            continue
        rec = {}
        nightly = _to_float(block.get("nightlyTemperatureCelsius"), 3)
        base = _to_float(block.get("baselineTemperatureCelsius"), 3)
        if nightly is not None:
            rec["skin_temp_c"] = nightly
        if base is not None:
            rec["skin_temp_base_c"] = base
        if nightly is not None and base is not None:
            rec["skin_temp_delta_c"] = round(nightly - base, 3)
        sd30 = _to_float(block.get("relativeNightlyStddev30dCelsius"), 3)
        if sd30 is not None:
            rec["skin_temp_sd30_c"] = sd30
        if rec:
            out.setdefault(day, {}).update(rec)
    return out


def parse_resp(points: list[dict]) -> dict[str, dict]:
    out = {}
    for pt in points or []:
        block = pt.get("dailyRespiratoryRate") or {}
        day = _civil_date_iso(block.get("date"))
        rr = _to_float(block.get("breathsPerMinute"), 2)
        if day and rr is not None:
            out.setdefault(day, {})["resp_rate"] = rr
    return out


def parse_spo2(points: list[dict]) -> dict[str, dict]:
    out = {}
    for pt in points or []:
        block = pt.get("dailyOxygenSaturation") or {}
        day = _civil_date_iso(block.get("date"))
        pct = _to_float(block.get("averagePercentage"), 2)
        if day and pct is not None:
            out.setdefault(day, {})["spo2_pct"] = pct
    return out


def parse_vo2(points: list[dict]) -> dict[str, dict]:
    out = {}
    for pt in points or []:
        block = pt.get("dailyVo2Max") or {}
        day = _civil_date_iso(block.get("date"))
        val = _to_float(block.get("vo2Max"), 1)
        if day and val is not None:
            out.setdefault(day, {})["vo2_max"] = val
    return out


def parse_sleep(points: list[dict], now_utc: datetime | None = None) -> dict[str, dict]:
    """Parse Google Health v4 `sleep` dataPoints, bucketed to IST wake day.

    When multiple sessions share a wake day, prefers `metadata.main`/`mainSleep`
    and breaks ties by longest `minutesAsleep`. When `now_utc` is provided,
    skips in-progress records and short recent/pre-dawn fragments so an
    unfinished night is never ingested as a full night's sleep.
    """
    candidates: dict[str, list[tuple[int, int, dict]]] = {}
    now_ist = now_utc.astimezone(IST_TZ) if now_utc is not None else None
    for pt in points or []:
        block = pt.get("sleep") or {}
        meta = block.get("metadata") or {}
        if meta.get("inProgress") is True or meta.get("isInProgress") is True:
            continue
        interval = block.get("interval") or {}
        start_dt = _parse_iso(interval.get("startTime"))
        end_dt = _parse_iso(interval.get("endTime"))
        if not start_dt or not end_dt or end_dt <= start_dt:
            continue

        start_ist = start_dt.astimezone(IST_TZ)
        end_ist = end_dt.astimezone(IST_TZ)
        wake_day = end_ist.date()
        wake_iso = wake_day.isoformat()

        summary = block.get("summary") or {}
        stages = {}
        for st in summary.get("stagesSummary") or []:
            stype = str(st.get("type", "")).upper()
            mins = _to_int(st.get("minutes"))
            if stype and mins is not None:
                stages[stype] = mins

        sleep_min = _to_int(summary.get("minutesAsleep"))
        if sleep_min is None and any(k in stages for k in ("DEEP", "REM", "LIGHT")):
            sleep_min = sum(stages.get(k, 0) for k in ("DEEP", "REM", "LIGHT"))
        in_bed_min = _to_int(summary.get("minutesInSleepPeriod"))
        if in_bed_min is None:
            in_bed_min = int(round((end_dt - start_dt).total_seconds() / 60.0))
        awake_min = _to_int(summary.get("minutesAwake"))
        if awake_min is None and "AWAKE" in stages:
            awake_min = stages["AWAKE"]

        if sleep_min is None or sleep_min <= 0:
            continue
        if now_utc is not None and now_ist is not None:
            age = now_utc - end_dt
            if age < timedelta(minutes=90) and sleep_min < 240:
                continue
            if (
                wake_day == now_ist.date()
                and end_ist.hour < 6
                and sleep_min < 180
                and now_ist.hour < 11
            ):
                continue

        rec = {"sleep_min": sleep_min}
        if in_bed_min is not None and in_bed_min > 0:
            rec["sleep_in_bed_min"] = in_bed_min
            rec["sleep_efficiency"] = round(min(100.0, 100.0 * sleep_min / in_bed_min), 1)
        if "DEEP" in stages:
            rec["sleep_deep_min"] = stages["DEEP"]
        if "REM" in stages:
            rec["sleep_rem_min"] = stages["REM"]
        if "LIGHT" in stages:
            rec["sleep_light_min"] = stages["LIGHT"]
        if awake_min is not None:
            rec["sleep_awake_min"] = awake_min

        rec["sleep_start_ist"] = start_ist.strftime("%H:%M")
        rec["sleep_end_ist"] = end_ist.strftime("%H:%M")

        # Signed minutes relative to wake-day 00:00 IST so 23:40 -> -20 and 00:20 -> +20
        mid_ist = start_ist + (end_ist - start_ist) / 2
        wake_midnight = datetime(wake_day.year, wake_day.month, wake_day.day, tzinfo=IST_TZ)
        rec["sleep_mid_min"] = int(round((mid_ist - wake_midnight).total_seconds() / 60.0))

        short_aw = block.get("shortAwakenings")
        if isinstance(short_aw, list):
            rec["sleep_awakenings"] = len(short_aw)

        # Compact merged asleep intervals (DEEP/LIGHT/REM) relative to wake-day 00:00 IST
        raw_spans = []
        for st in block.get("stages") or []:
            if str(st.get("type", "")).upper() not in ("DEEP", "LIGHT", "REM"):
                continue
            s_dt = _parse_iso(st.get("startTime"))
            e_dt = _parse_iso(st.get("endTime"))
            if not s_dt or not e_dt or e_dt <= s_dt:
                continue
            s_rel = int(round((s_dt.astimezone(IST_TZ) - wake_midnight).total_seconds() / 60.0))
            e_rel = int(round((e_dt.astimezone(IST_TZ) - wake_midnight).total_seconds() / 60.0))
            if e_rel > s_rel:
                raw_spans.append((s_rel, e_rel))
        if raw_spans:
            raw_spans.sort()
            merged_spans = [list(raw_spans[0])]
            for s_rel, e_rel in raw_spans[1:]:
                if s_rel <= merged_spans[-1][1]:
                    merged_spans[-1][1] = max(merged_spans[-1][1], e_rel)
                else:
                    merged_spans.append([s_rel, e_rel])
            rec["sleep_asleep_spans"] = merged_spans

        rec["_sleep_window"] = (interval.get("startTime"), interval.get("endTime"))

        meta = block.get("metadata") or {}
        is_main = 1 if (meta.get("main") is True or meta.get("mainSleep") is True) else 0
        candidates.setdefault(wake_iso, []).append((is_main, sleep_min, rec))

    out = {}
    for day, items in candidates.items():
        items.sort(key=lambda t: (t[0], t[1]), reverse=True)
        out[day] = items[0][2]
    return out


def parse_sleep_hr_curve(rollup_points: list[dict], start_iso: str, end_iso: str) -> dict:
    """Summarize 30-min sleep HR rollup buckets into nadir timing and curve shape."""
    start_dt = _parse_iso(start_iso)
    end_dt = _parse_iso(end_iso)
    if not start_dt or not end_dt or end_dt <= start_dt:
        return {}
    total_s = (end_dt - start_dt).total_seconds()

    buckets = []
    for pt in rollup_points or []:
        hr = pt.get("heartRate") or {}
        avg = _to_float(hr.get("beatsPerMinuteAvg"))
        if avg is None:
            continue
        b_start = _parse_iso(pt.get("startTime"))
        b_end = _parse_iso(pt.get("endTime"))
        if not b_start or not b_end or b_end <= b_start:
            continue
        b_mid = b_start + (b_end - b_start) / 2
        frac = max(0.0, min(1.0, (b_mid - start_dt).total_seconds() / total_s))
        b_min = _to_int(hr.get("beatsPerMinuteMin"))
        buckets.append((b_start, frac, avg, b_min))

    if len(buckets) < 3:
        return {}
    buckets.sort(key=lambda x: x[0])

    nadir = min(buckets, key=lambda x: x[2])
    nadir_pct = round(100.0 * nadir[1], 1)
    nadir_bpm = round(nadir[2], 1)

    first_vals = [b[2] for b in buckets if b[1] < 0.5]
    second_vals = [b[2] for b in buckets if b[1] >= 0.5]
    first_bpm = round(sum(first_vals) / len(first_vals), 1) if first_vals else nadir_bpm
    second_bpm = round(sum(second_vals) / len(second_vals), 1) if second_vals else nadir_bpm

    end_rise = buckets[-1][2] - nadir[2]
    half_diff = second_bpm - first_bpm
    if 25.0 <= nadir_pct <= 65.0 and end_rise >= 2.0:
        curve = "hammock"
    elif half_diff <= -2.0 and nadir_pct > 55.0:
        curve = "downward"
    elif half_diff >= 2.0 and nadir_pct < 45.0:
        curve = "upward"
    else:
        curve = "flat"

    out = {
        "sleep_hr_nadir_bpm": nadir_bpm,
        "sleep_hr_nadir_pct": nadir_pct,
        "sleep_hr_first_half_bpm": first_bpm,
        "sleep_hr_second_half_bpm": second_bpm,
        "sleep_hr_curve": curve,
    }
    mins = [b[3] for b in buckets if b[3] is not None]
    if mins:
        out["sleep_hr_min_bpm"] = min(mins)
    return out


def _parse_seconds_min(val) -> int | None:
    if val is None:
        return None
    s = str(val).strip()
    if s.endswith("s"):
        s = s[:-1]
    secs = _to_float(s)
    return int(round(secs / 60.0)) if secs is not None else None


def parse_exercises(points: list[dict]) -> dict[str, dict]:
    """Parse Google Health v4 `exercise` sessions, deduplicating overlapping same-type imports."""
    by_day: dict[str, list[dict]] = {}
    for pt in points or []:
        ex = pt.get("exercise") or {}
        iv = ex.get("interval") or {}
        s_dt = _parse_iso(iv.get("startTime"))
        e_dt = _parse_iso(iv.get("endTime"))
        if not s_dt or not e_dt or e_dt <= s_dt:
            continue
        s_ist = s_dt.astimezone(IST_TZ)
        e_ist = e_dt.astimezone(IST_TZ)
        day = s_ist.date().isoformat()
        ex_type = str(ex.get("exerciseType") or "UNKNOWN").upper()
        ms = ex.get("metricsSummary") or {}
        ds = pt.get("dataSource") or {}
        dur_min = int(round((e_dt - s_dt).total_seconds() / 60.0))
        if dur_min <= 0:
            continue

        item = {
            "type": ex_type,
            "start_ist": s_ist.strftime("%H:%M"),
            "end_ist": e_ist.strftime("%H:%M"),
            "duration_min": dur_min,
            "_s": s_dt.timestamp(),
            "_e": e_dt.timestamp(),
            "_fitbit": 1 if str(ds.get("platform", "")).upper() == "FITBIT" else 0,
        }
        avg_hr = _to_int(ms.get("averageHeartRateBeatsPerMinute"))
        if avg_hr is not None:
            item["avg_hr"] = avg_hr
        azm = _to_int(ms.get("activeZoneMinutes"))
        if azm is not None:
            item["azm"] = azm
        kcal = _to_int(ms.get("caloriesKcal"))
        if kcal is not None:
            item["kcal"] = kcal
        dist_mm = _to_float(ms.get("distanceMillimeters"))
        if dist_mm is not None and dist_mm > 0:
            item["distance_km"] = round(dist_mm / 1_000_000.0, 2)
        steps = _to_int(ms.get("steps"))
        if steps is not None:
            item["steps"] = steps
        zones = ms.get("heartRateZoneDurations") or {}
        for zk, dest in (
            ("moderateTime", "zone_mod_min"),
            ("vigorousTime", "zone_vig_min"),
            ("peakTime", "zone_peak_min"),
        ):
            zm = _parse_seconds_min(zones.get(zk))
            if zm is not None:
                item[dest] = zm
        by_day.setdefault(day, []).append(item)

    out = {}
    for day, items in by_day.items():
        # Prefer records with HR, then platform==FITBIT, then longer duration.
        items.sort(key=lambda x: (1 if "avg_hr" in x else 0, x["_fitbit"], x["duration_min"]), reverse=True)
        kept = []
        for cand in items:
            dup = False
            for k in kept:
                if k["type"] == cand["type"] and cand["_s"] <= k["_e"] + 900 and k["_s"] <= cand["_e"] + 900:
                    dup = True
                    break
            if not dup:
                kept.append(cand)
        kept.sort(key=lambda x: x["_s"])
        clean = [{k: v for k, v in x.items() if not k.startswith("_")} for x in kept]
        if clean:
            out[day] = {"exercises": clean}
    return out


def parse_rollup(points: list[dict], data_type: str) -> dict[str, dict]:
    """Parse `rollupDataPoints` from `dataPoints:dailyRollUp`.

    Preserves explicit zeros (`"0"` -> 0) and leaves unworn days (where the
    metric sub-object is omitted) absent.
    """
    out = {}
    for pt in points or []:
        day = _civil_date_iso(pt.get("civilStartTime"))
        if not day:
            continue
        if data_type == "steps":
            blk = pt.get("steps")
            if isinstance(blk, dict) and "countSum" in blk:
                val = _to_int(blk.get("countSum"))
                if val is not None:
                    out.setdefault(day, {})["steps"] = val
        elif data_type == "active-zone-minutes":
            blk = pt.get("activeZoneMinutes")
            if isinstance(blk, dict):
                zone_map = (
                    ("sumInFatBurnHeartZone", "azm_fat_burn"),
                    ("sumInCardioHeartZone", "azm_cardio"),
                    ("sumInPeakHeartZone", "azm_peak"),
                )
                zone_vals = []
                rec = {}
                for src_k, dst_k in zone_map:
                    if src_k in blk:
                        v = _to_int(blk.get(src_k))
                        if v is not None:
                            rec[dst_k] = v
                            zone_vals.append(v)
                if zone_vals:
                    rec["azm"] = sum(zone_vals)
                    out.setdefault(day, {}).update(rec)
                elif "minutesSum" in blk:
                    val = _to_int(blk.get("minutesSum"))
                    if val is not None:
                        out.setdefault(day, {})["azm"] = val
        elif data_type == "active-minutes":
            blk = pt.get("activeMinutes")
            if isinstance(blk, dict):
                level_map = {
                    "LIGHT": "active_light_min",
                    "MODERATE": "active_mod_min",
                    "VIGOROUS": "active_vig_min",
                }
                rec = {}
                for item in blk.get("activeMinutesRollupByActivityLevel") or []:
                    lvl = str(item.get("activityLevel", "")).upper()
                    if lvl in level_map:
                        v = _to_int(item.get("activeMinutesSum"))
                        if v is not None:
                            rec[level_map[lvl]] = v
                if rec:
                    out.setdefault(day, {}).update(rec)
        elif data_type == "total-calories":
            blk = pt.get("totalCalories")
            if isinstance(blk, dict):
                raw_kcal = blk.get("kcalSum")
                if raw_kcal is None:
                    raw_kcal = (blk.get("energy") or {}).get("value")
                val = _to_int(raw_kcal)
                if val is not None:
                    out.setdefault(day, {})["total_kcal"] = val
        elif data_type == "daily-vo2-max":
            blk = pt.get("dailyVo2Max")
            if isinstance(blk, dict) and "vo2Max" in blk:
                val = _to_float(blk.get("vo2Max"), 1)
                if val is not None:
                    out.setdefault(day, {})["vo2_max"] = val
    return out


def merge_days(existing_days: list[dict], incoming_by_date: dict[str, dict]) -> list[dict]:
    """Merge incoming per-day fields into existing days, preserving untouched older dates."""
    by_day = {}
    for row in existing_days or []:
        d = row.get("d")
        if d:
            by_day[d] = dict(row)
    for d, fields in (incoming_by_date or {}).items():
        if not fields:
            continue
        cur = by_day.setdefault(d, {"d": d})
        cur.update(fields)
        cur["d"] = d
    return [by_day[d] for d in sorted(by_day)]


# --------------------------------------------------------------- HTTP client

def load_credentials(tokens_path: Path = TOKENS_PATH):
    cid = os.environ.get("GOOGLE_HEALTH_CLIENT_ID")
    csec = os.environ.get("GOOGLE_HEALTH_CLIENT_SECRET")
    rtok = os.environ.get("GOOGLE_HEALTH_REFRESH_TOKEN")
    if cid and csec and rtok:
        return cid, csec, rtok
    if tokens_path.exists():
        with open(tokens_path, encoding="utf-8") as f:
            data = json.load(f)
        cid = cid or data.get("client_id")
        csec = csec or data.get("client_secret")
        rtok = rtok or data.get("refresh_token")
        if cid and csec and rtok:
            return cid, csec, rtok
    return None


def refresh_access_token(client_id: str, client_secret: str, refresh_token: str) -> str:
    body = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    token = data.get("access_token")
    if not token:
        raise RuntimeError("OAuth refresh response did not contain access_token")
    return token


def _http_json(url: str, access_token: str, payload=None):
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
    }
    data = None
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def fetch_data_points(access_token: str, data_type: str, filter_expr: str | None = None) -> list[dict]:
    points = []
    page_token = None
    while True:
        params = {"pageSize": "100"}
        if filter_expr:
            params["filter"] = filter_expr
        if page_token:
            params["pageToken"] = page_token
        url = f"{BASE_URL}/{data_type}/dataPoints?{urllib.parse.urlencode(params)}"
        resp = _http_json(url, access_token)
        points.extend(resp.get("dataPoints") or [])
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return points


def fetch_daily_rollup(
    access_token: str, data_type: str, start_date: date, end_date: date, chunk_days: int
) -> list[dict]:
    points = []
    for c_start, c_end in date_chunks(start_date, end_date, chunk_days):
        end_exclusive = c_end + timedelta(days=1)
        page_token = None
        while True:
            body = {
                "range": {
                    "start": _civil_dt(c_start),
                    "end": _civil_dt(end_exclusive),
                },
                "windowSizeDays": 1,
                "pageSize": 90,
            }
            if page_token:
                body["pageToken"] = page_token
            url = f"{BASE_URL}/{data_type}/dataPoints:dailyRollUp"
            resp = _http_json(url, access_token, payload=body)
            points.extend(resp.get("rollupDataPoints") or [])
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
    return points


def _daily_filter(field_prefix: str, start_date: date, end_date: date) -> str:
    end_exclusive = end_date + timedelta(days=1)
    return (
        f'{field_prefix}.date >= "{start_date.isoformat()}" AND '
        f'{field_prefix}.date < "{end_exclusive.isoformat()}"'
    )


def _sleep_filter(start_date: date, end_date: date) -> str:
    # Widen by 1 day on the left because a night waking on start_date began the evening prior.
    start_ts = datetime(start_date.year, start_date.month, start_date.day, tzinfo=IST_TZ) - timedelta(days=1)
    end_ts = datetime(end_date.year, end_date.month, end_date.day, tzinfo=IST_TZ) + timedelta(days=1)
    s_utc = start_ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    e_utc = end_ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f'sleep.interval.end_time >= "{s_utc}" AND sleep.interval.end_time < "{e_utc}"'


def _load_existing(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return data.get("days") or []


def _load_schema_version(path: Path) -> int:
    if not path.exists():
        return 0
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return int(data.get("schema_version") or 1)


def _save_atomic(path: Path, days: list[dict]):
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "source": "google-health-v4",
        "day_count": len(days),
        "first_date": days[0]["d"] if days else None,
        "last_date": days[-1]["d"] if days else None,
        "days": days,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    tmp.replace(path)


def fetch_sleep_hr_nadir(access_token: str, start_iso: str, end_iso: str) -> dict:
    body = {
        "range": {"startTime": start_iso, "endTime": end_iso},
        "windowSize": "1800s",
        "pageSize": 50,
    }
    url = f"{BASE_URL}/heart-rate/dataPoints:rollUp"
    resp = _http_json(url, access_token, payload=body)
    return parse_sleep_hr_curve(resp.get("rollupDataPoints") or [], start_iso, end_iso)


def fetch_exercises(access_token: str, start_date: date, end_date: date, max_pages: int = 15) -> list[dict]:
    """Page newest-first `/exercise/dataPoints` (no filter) stopping before `start_date - 1d`."""
    cutoff = start_date - timedelta(days=1)
    points = []
    page_token = None
    for _ in range(max_pages):
        params = {"pageSize": "100"}
        if page_token:
            params["pageToken"] = page_token
        url = f"{BASE_URL}/exercise/dataPoints?{urllib.parse.urlencode(params)}"
        resp = _http_json(url, access_token)
        batch = resp.get("dataPoints") or []
        if not batch:
            break
        points.extend(batch)
        # Check oldest startTime on this page for early stop
        oldest = None
        for pt in batch:
            s_dt = _parse_iso(((pt.get("exercise") or {}).get("interval") or {}).get("startTime"))
            if s_dt:
                d_ist = s_dt.astimezone(IST_TZ).date()
                if oldest is None or d_ist < oldest:
                    oldest = d_ist
        page_token = resp.get("nextPageToken")
        if not page_token or (oldest is not None and oldest < cutoff):
            break
    return points


def fetch_all(
    access_token: str,
    start_date: date,
    end_date: date,
    existing_by_date: dict[str, dict] | None = None,
    now_utc: datetime | None = None,
    allow_partial_today: bool = False,
) -> dict[str, dict]:
    merged: dict[str, dict] = {}
    existing_by_date = existing_by_date or {}
    now_utc = now_utc or datetime.now(timezone.utc)
    now_ist = now_utc.astimezone(IST_TZ)
    today_ist = now_ist.date()

    def _absorb(parsed: dict[str, dict]):
        for d, fields in parsed.items():
            if start_date.isoformat() <= d <= end_date.isoformat():
                merged.setdefault(d, {}).update(fields)

    daily_specs = [
        ("daily-heart-rate-variability", "daily_heart_rate_variability", parse_hrv),
        ("daily-resting-heart-rate", "daily_resting_heart_rate", parse_rhr),
        ("daily-sleep-temperature-derivations", "daily_sleep_temperature_derivations", parse_temp),
        ("daily-respiratory-rate", "daily_respiratory_rate", parse_resp),
        ("daily-oxygen-saturation", "daily_oxygen_saturation", parse_spo2),
        ("daily-vo2-max", "daily_vo2_max", parse_vo2),
    ]
    for dtype, prefix, parser_fn in daily_specs:
        try:
            pts = fetch_data_points(access_token, dtype, _daily_filter(prefix, start_date, end_date))
            _absorb(parser_fn(pts))
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                print(f"warning: skipping {dtype} (HTTP {exc.code})", file=sys.stderr)
            else:
                raise

    sleep_windows: dict[str, tuple[str, str]] = {}
    try:
        sleep_pts = fetch_data_points(access_token, "sleep", _sleep_filter(start_date, end_date))
        parsed_sleep = parse_sleep(sleep_pts, now_utc=now_utc)
        for d, rec in parsed_sleep.items():
            win = rec.pop("_sleep_window", None)
            if win and win[0] and win[1]:
                sleep_windows[d] = win
        _absorb(parsed_sleep)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            print(f"warning: skipping sleep (HTTP {exc.code})", file=sys.stderr)
        else:
            raise

    # Fetch 30-min nocturnal HR rollups for recent nights missing nadir or inside recheck window
    nadir_cutoff = max(start_date, end_date - timedelta(days=NADIR_BACKFILL_DAYS - 1))
    recheck_cutoff = end_date - timedelta(days=RECHECK_DAYS)
    for d in sorted(sleep_windows):
        d_obj = date.fromisoformat(d)
        if d_obj < nadir_cutoff or d_obj > end_date:
            continue
        prev = existing_by_date.get(d) or {}
        if prev.get("sleep_hr_nadir_pct") is not None and d_obj < recheck_cutoff:
            continue
        s_iso, e_iso = sleep_windows[d]
        try:
            curve = fetch_sleep_hr_nadir(access_token, s_iso, e_iso)
            if curve:
                merged.setdefault(d, {}).update(curve)
        except urllib.error.HTTPError as exc:
            if exc.code in (400, 403, 404):
                print(f"warning: skipping sleep HR nadir for {d} (HTTP {exc.code})", file=sys.stderr)
            else:
                raise

    rollup_end = (
        end_date
        if (allow_partial_today or now_ist.hour >= 22)
        else min(end_date, today_ist - timedelta(days=1))
    )
    if start_date <= rollup_end:
        for dtype, chunk_days in ROLLUP_CHUNKS.items():
            try:
                pts = fetch_daily_rollup(access_token, dtype, start_date, rollup_end, chunk_days)
                _absorb(parse_rollup(pts, dtype))
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 404):
                    print(f"warning: skipping {dtype} (HTTP {exc.code})", file=sys.stderr)
                else:
                    raise

    try:
        ex_pts = fetch_exercises(access_token, start_date, end_date)
        _absorb(parse_exercises(ex_pts))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            print(f"warning: skipping exercise (HTTP {exc.code})", file=sys.stderr)
        else:
            raise

    return merged


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=str(OUT_DEFAULT), help="Output JSON path (default: fitbit.json)")
    parser.add_argument("--days", type=int, default=DEFAULT_BACKFILL_DAYS, help="Initial backfill days")
    parser.add_argument("--start", type=date.fromisoformat, help="Override start date (YYYY-MM-DD)")
    parser.add_argument("--end", type=date.fromisoformat, help="Override end date (YYYY-MM-DD)")
    parser.add_argument("--full", action="store_true", help="Ignore existing cache and refetch full window")
    parser.add_argument("--optional", action="store_true", help="Exit 0 if credentials are not configured")
    args = parser.parse_args(argv)

    creds = load_credentials()
    if not creds:
        if args.optional:
            print("Google Health credentials not configured; skipping Fitbit Air fetch.")
            return 0
        sys.exit(
            "Google Health credentials not found. Set GOOGLE_HEALTH_CLIENT_ID, "
            "GOOGLE_HEALTH_CLIENT_SECRET, GOOGLE_HEALTH_REFRESH_TOKEN or run "
            "scripts/auth_google_health.py."
        )

    out_path = Path(args.out)
    existing = [] if args.full else _load_existing(out_path)
    needs_upgrade = bool(existing) and not args.full and not args.start and _load_schema_version(out_path) < SCHEMA_VERSION
    today_ist = datetime.now(IST_TZ).date()
    end_date = args.end or today_ist
    default_start = end_date - timedelta(days=max(1, args.days) - 1)

    if args.start:
        start_date = args.start
    elif needs_upgrade:
        print(f"upgrading Fitbit cache schema -> v{SCHEMA_VERSION}; running full {args.days}d backfill")
        start_date = default_start
    elif existing:
        last_saved = date.fromisoformat(existing[-1]["d"])
        start_date = max(last_saved - timedelta(days=RECHECK_DAYS), default_start)
    else:
        start_date = default_start

    access_token = refresh_access_token(*creds)
    existing_by_date = {r["d"]: r for r in existing if r.get("d")}
    incoming = fetch_all(
        access_token,
        start_date,
        end_date,
        existing_by_date=existing_by_date,
        allow_partial_today=bool(args.end),
    )
    merged = merge_days(existing, incoming)
    _save_atomic(out_path, merged)
    print(f"fetched Fitbit Air ({start_date} -> {end_date}): {len(incoming)} days updated, {len(merged)} total in {out_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
