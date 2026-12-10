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

ROLLUP_CHUNKS = {
    "steps": 90,
    "active-zone-minutes": 14,
    "total-calories": 14,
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


def parse_sleep(points: list[dict]) -> dict[str, dict]:
    """Parse Google Health v4 `sleep` dataPoints, bucketed to IST wake day.

    When multiple sessions share a wake day, prefers `metadata.main`/`mainSleep`
    and breaks ties by longest `minutesAsleep`.
    """
    candidates: dict[str, list[tuple[int, int, dict]]] = {}
    for pt in points or []:
        block = pt.get("sleep") or {}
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

        meta = block.get("metadata") or {}
        is_main = 1 if (meta.get("main") is True or meta.get("mainSleep") is True) else 0
        candidates.setdefault(wake_iso, []).append((is_main, sleep_min, rec))

    out = {}
    for day, items in candidates.items():
        items.sort(key=lambda t: (t[0], t[1]), reverse=True)
        out[day] = items[0][2]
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
                zone_keys = (
                    "sumInFatBurnHeartZone",
                    "sumInCardioHeartZone",
                    "sumInPeakHeartZone",
                )
                zone_vals = [_to_int(blk.get(k)) for k in zone_keys if k in blk]
                zone_vals = [v for v in zone_vals if v is not None]
                if zone_vals:
                    out.setdefault(day, {})["azm"] = sum(zone_vals)
                elif "minutesSum" in blk:
                    val = _to_int(blk.get("minutesSum"))
                    if val is not None:
                        out.setdefault(day, {})["azm"] = val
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


def _save_atomic(path: Path, days: list[dict]):
    payload = {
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


def fetch_all(access_token: str, start_date: date, end_date: date) -> dict[str, dict]:
    merged: dict[str, dict] = {}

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

    try:
        sleep_pts = fetch_data_points(access_token, "sleep", _sleep_filter(start_date, end_date))
        _absorb(parse_sleep(sleep_pts))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            print(f"warning: skipping sleep (HTTP {exc.code})", file=sys.stderr)
        else:
            raise

    for dtype, chunk_days in ROLLUP_CHUNKS.items():
        try:
            pts = fetch_daily_rollup(access_token, dtype, start_date, end_date, chunk_days)
            _absorb(parse_rollup(pts, dtype))
        except urllib.error.HTTPError as exc:
            if exc.code in (403, 404):
                print(f"warning: skipping {dtype} (HTTP {exc.code})", file=sys.stderr)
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
    today_ist = datetime.now(IST_TZ).date()
    end_date = args.end or today_ist
    default_start = end_date - timedelta(days=max(1, args.days) - 1)

    if args.start:
        start_date = args.start
    elif existing:
        last_saved = date.fromisoformat(existing[-1]["d"])
        start_date = max(last_saved - timedelta(days=RECHECK_DAYS), default_start)
    else:
        start_date = default_start

    access_token = refresh_access_token(*creds)
    incoming = fetch_all(access_token, start_date, end_date)
    merged = merge_days(existing, incoming)
    _save_atomic(out_path, merged)
    print(f"fetched Fitbit Air ({start_date} -> {end_date}): {len(incoming)} days updated, {len(merged)} total in {out_path.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
