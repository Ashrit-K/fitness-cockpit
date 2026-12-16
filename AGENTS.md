# AGENTS.md — fitness-cockpit

Instructions for AI coding agents working in `/Users/ashrit/dev/weight-tracker` (published at `https://ashrit-k.github.io/fitness-cockpit/` from `https://github.com/Ashrit-K/fitness-cockpit`).

## Project Overview

`fitness-cockpit` is a static, zero-framework personal training, body-composition, and recovery instrument panel rebuilt 5× daily while awake (`11:15`, `14:15`, `17:15`, `20:15`, `23:15 IST`) by GitHub Actions. It joins Liftosaur strength/bodyweight/tape logs with Fitbit Air physiology/sleep/NEAT telemetry from Google Health API v4, automatically classifies bodyweight regime (`cut` / `maintain` / `gain`), bundles the computed report into a PIN-encrypted `report.enc`, and renders client-side in vanilla SVG across a progressive-disclosure `v1` (`index.html`) and preserved classic `v0` (`v0.html`).

## Architecture & File Map

Each pipeline stage reads JSON files and writes JSON files so stages run independently:

| File | Role |
| --- | --- |
| `fetch.py` | Liftosaur MCP JSON-RPC (Bearer `LIFTOSAUR_TOKEN`) → `weights.json`, `measurements.json`, `history.json`, `custom_exercises.json` |
| `fetch_fitbit.py` | Google Health API v4 (`health.googleapis.com/v4`, OAuth 2.0 refresh token) incremental sync (`SCHEMA_VERSION = 2`: 120d initial/upgrade backfill, 7d recheck, 30-night sleep HR nadir, exercises) → `fitbit.json` (gitignored; persisted across CI runs as `fitbit.enc`) |
| `scripts/auth_google_health.py` | One-time local PKCE loopback OAuth bootstrap (`http://127.0.0.1:8765/callback`) → `.google_health_tokens.json` (`0600`, gitignored) |
| `muscle_map.py`, `data/exercises.ts` | Vendored Liftosaur exercise DB → `muscle_map.json` (static, non-personal) |
| `groups.py`, `landmarks.py`, `patterns.py`, `body_map.py`, `lifto_parse.py` | Muscle taxonomy (10 broad groups → 6 areas), RP MEV/MAV/MRV landmarks, movement-pattern grouping, anatomy SVG mapping, Liftohistory parser, 15-min re-weigh collapsing |
| `chart.py`, `volume.py` | Legacy matplotlib chart generators + `stats.json` (dense-window cut trend & target rate) |
| `report.py` | Pure-functional stdlib analytics engine (`build()` takes data dicts and returns one dict; tests never touch disk) → `report.json` |
| `crypto_store.py` | PBKDF2-SHA256 (`600,000` iterations) + AES-256-GCM (`cryptography` `AESGCM`) bundling `{report, stats}` → `report.enc` and `fitbit.json` → `fitbit.enc`, byte-compatible with browser Web Crypto `crypto.subtle` |
| `index.html` | **v1** Bevel-inspired progressive-disclosure instrument panel: high-contrast dark theme, sticky top bar with `v1 \| v0` switcher & dynamic regime pill, 4 circular-ring hero cards (2×2 mobile / 4-up desktop), evidence-based Momentum wins strip, conditional attention bar, 4 focused domain tabs (`Body & Phase`, `Recovery & Sleep` with plain-English Verdict banner + composite pill, 28-night **Organic Agate Corona** (`3B Sapphire → Glacier` CVD-safe asymmetric healthy-`μ` spectrum, outer `7d Caps: On`, obsidian `#080c13` component-dark inset) + `#3` **Organic Wave Ribbon** gliding jewel + 5 interactive companion rows with live `Z-score (σ) \| Score (/10)` switcher, Guardrails strip, and interactive single-metric `σ \| Raw` × `14D \| 30D \| 60D` Trend Explorer, `Training` with 6-week **Volume Agate Corona** (10 muscles × 6 weeks, two-sided RP Goldilocks extension of `3B Sapphire → Glacier`, `#3` Organic Wave Ribbon, 10 interactive companion rows) above side-by-side Anatomy map + Current block ramp, `Activity & Cardio` with Waking-day split pill bar), and collapsed `<details>` deep-dive drawers |
| `v0.html` | Preserved classic full-scroll **v0** dashboard with top-rail `v1 \| v0` switcher (shares `tl-pin` and `tl-theme` `localStorage` with `index.html`) |
| `.github/workflows/update.yml` | Scheduled + manual CI pipeline (decrypt cache → fetch → build → `pytest` → encrypt & publish) |
| `tests/` | Unit tests (`test_report.py`, `test_fitbit.py`, `test_crypto.py`, `test_volume.py`, etc.) |
| `fetch_nutrition.py`, `data/nutrition.json`, `scripts/pull_nutrition.sh`, `scripts/com.ashrit.weight-tracker.nutrition.plist` | **Local-only** untracked MyFitnessPal Chrome-cookie pull. Never stage or commit these to the public repo. |

## Data & Computation Rules (Non-Negotiable)

- **Pure-functional `report.py`:** Keep `report.py` stdlib-only and pure-functional (`build(records, weights, customs, builtins, now=None, meas=None, fitbit=None)`). Keep `meas=None` and `fitbit=None` backward-compatible so partial inputs degrade cleanly.
- **Work sets & lifting conventions:**
  - Exclude warmups everywhere.
  - Drop cardio (`Incline Walking`, `Elliptical Machine`) from set/rep/tonnage stats.
  - Unilateral sets (`1x8|8`) count as **1 set**; load is counted once, not twice.
  - Effective sets credit `1.0` to target groups and `0.5` (`SYNERGIST_CREDIT`) to assisting groups.
  - Epley e1RM (`w × (1 + reps/30)`) takes the best set per training day, excludes sets `> 15` reps, and excludes machine/cable stacks (`Leverage Machine`, `Machine`, `Cable`, `Pulldown`, `Pushdown`).
- **Timezones (IST = UTC+05:30):**
  - Liftosaur strips local offsets and stores UTC; add `+05:30` for clock-time views.
  - Fitbit sleep sessions bucket to their **IST wake-up date**. Sleep midpoint (`sleep_mid_min`) is stored as signed minutes relative to wake-day `00:00 IST` (e.g. `23:45` → `-15`, `00:15` → `+15`) so SD calculations never wrap around midnight.
- **Noise-floor & anti-black-box rigor:**
  - Headline weight is a 7-day Gaussian-smoothed estimate against `GOAL_KG = 64.0` (and personal nightly sleep goal is `SLEEP_GOAL_MIN = 480` = 8h); re-weighs within 15 minutes replace rather than average.
  - Tape readings carry a `±0.25 in` noise floor propagated through all shape ratios (`da/b + a·db/b²`); moves inside the noise band are reported `flat`, never as progress. Do not invent targets lacking evidence (`shoulder_chest`, `shoulder_hip` stay targetless).
  - Recovery/autonomic metrics compare against a **strictly-prior 28-day personal baseline** (today excluded from its own baseline). Never add opaque black-box readiness scores. Every physiological metric (HRV `lnRMSSD`, RHR, HRV CV, non-REM HR dip, HRV entropy, guardrails, sleep duration, steps) exposes a transparent **directional z-score (`good_z`)** clamped to `[-3, +3]` where `+σ` is always better (`≥ +1.0σ` = Great, `+0.5..+1.0σ` = Strong, `±0.5σ` = Normal, `−1.0..−0.5σ` = Watch, `≤ −1.0σ` = Strained) and an invertible linear `0–10` index (`score10 = clamp(6.0 + 2.0 * z, 0, 10)`). `recovery.summary.composite` is the unweighted mean of available core autonomic `good_z`s (safety-capped on `warn`/`bad` guardrails or Plews `maladaptation`), paired with `recovery.summary.verdict` (`push` / `steady` / `easy` / `recover` / `calibrating`). Filter non-finite (`NaN`/`Infinity`) inputs in `_rolling_metric` and `_hrv_ln_metrics`, and dump `report.json` with `allow_nan=False`.
  - **Automatic regime detection (`detect_regime` in `report.py`):** Carries the last logged weigh-in forward flat through the cron update date (`now`) when recent weigh-ins are absent, then runs a 28-day OLS slope over the carried-forward series to classify `cut` (`≤ -0.15 kg/wk`), `maintain` (`±0.15 kg/wk`), or `gain` (`≥ +0.15 kg/wk`). Extended carry-forwards (`≥14d` in `maintain`) set `confidence: "assumed"` and track `real_readings_28d`, `carried_forward`, `carried_days`, and `as_of` so the UI renders a dashed `"assumed flat"` extension cleanly without stale-weight nags.
  - **Dynamic Momentum & Attention (`momentum_highlights` in `report.py`):** Surfaces noise-floor-validated positive trends across Body, Tape/Comp, Recovery, Sleep, Strength, and Cardio (max 2 per domain in top 6 for balance; never fires on flat tape, sub-noise moves, or carried-forward flat weight when `real_readings_28d < 4`; down-ranks stale tape `>35d` with `"as of DD Mon"` context) alongside a deterministic watch-cue list (`attention`).
  - **Six Fitbit Air sports-science measures in `report.py` / `index.html`:**
    1. **Plews / Buchheit / Altini HRV:** `lnRMSSD` 7-day rolling mean (`s7_geo_ms`) against 28-day Smallest Worthwhile Change (`SWC = ±0.5 SD`), paired with 7-day `lnRMSSD_CV` (`cv7`) and 4-state quadrant (`adapting`, `acute-load`, `overreaching`, `maladaptation`).
    2. **Autonomic depth:** Nocturnal non-REM HR dip % (`(rhr - non_rem_hr) / rhr`), HRV Shannon entropy (`hrv_entropy`, downward-only guardrail), and deep-sleep RMSSD (`hrv_deep_ms` + delta vs. all-night).
    3. **True Sleep Regularity Index (SRI, 0–100) + awakenings:** Phillips/Windred 5-minute epoch 14-day state-matching probability computed in a noon-to-noon (`+720 min`) frame from merged `sleep_asleep_spans` (requiring `≥5` consecutive pairs), plus 7-day short awakenings.
    4. **Nocturnal HR nadir & curve shape:** 30-minute sleep HR rollups (`POST /heart-rate/dataPoints:rollUp`) over the last 30 nights measuring nadir timing (`%` into sleep period; ideal early recovery `15–55%`), nadir bpm, and curve shape (`hammock`, `downward`, `flat`, `upward`).
    5. **NEAT compensation & expenditure:** 7d vs. 28d steps drift % (warn `<= -10%`), zone-split AZM (`fat_burn` Z2 vs. `cardio`/`peak`), daily `active-minutes` (`light`/`moderate`/`vigorous` + waking sedentary minutes), and 7d vs. 28d total kcal expenditure.
    6. **Session cardio & incline finishers:** Deduplicated `STRENGTH_TRAINING` (preferring Fitbit HR records over Apple Health/Liftosaur imports) and `INCLINE_WALK`/cardio finishers (with `hr_per_kmh` aerobic efficiency), rendered in a dedicated side-by-side HR panel and merged into Liftosaur `recent` session tooltips (`session_hr`, `session_azm`, `finisher_hr`, `finisher_km`).
- **Google Health API v4 (`health.googleapis.com/v4`) quirks:**
  - `GET /dataPoints?filter=` accepts **only closed-open `>=` and `<`** (never `<=`), uses snake_case field prefixes (`daily_heart_rate_variability.date`), and requires the `sleep.` prefix on sleep filters (`sleep.interval.end_time`).
  - `POST /dataPoints:dailyRollUp` requires nested `CivilDateTime` objects (`{"date": {"year": Y, "month": M, "day": D}, "time": {"hours": 0}}`) for `range.start`/`range.end`, and returns `civilStartTime` in the same nested `{date, time}` shape.
  - Rollup date-span caps: **14 days** max per request for `active-zone-minutes`, `total-calories`, and `active-minutes`; **90 days** for `steps`.
  - Intraday HR nadir uses `POST /heart-rate/dataPoints:rollUp` with `range: {startTime, endTime}` and `windowSize: "1800s"` (1 fast request per night).
  - Exercises use unfiltered newest-first `GET /exercise/dataPoints?pageSize=100` with early stop once oldest `startTime < start_date - 1d` (server rejects `exercise.interval.*` filters). Deduplicate overlapping same-type sessions within 15 min, preferring records with `avg_hr` and `dataSource.platform == "FITBIT"`.
  - Live response fields: `steps.countSum`, `activeZoneMinutes.{sumInFatBurnHeartZone, sumInCardioHeartZone, sumInPeakHeartZone}`, `activeMinutes.activeMinutesRollupByActivityLevel`, `totalCalories.kcalSum`, `dailyHeartRateVariability.{entropy, nonRemHeartRateBeatsPerMinute, deepSleepRootMeanSquareOfSuccessiveDifferencesMilliseconds}`, `sleep.{stages, shortAwakenings}`. `daily-vo2-max` is a `GET /dataPoints` type (not rollup). `daily-cardio-load` and `daily-readiness` return HTTP 400 (not exposed on v4).
  - `SCHEMA_VERSION = 2` in `fetch_fitbit.py`: when an older `fitbit.json` cache lacks `schema_version >= 2`, `fetch_fitbit.py` automatically runs one full 120d backfill on CI and persists `"schema_version": 2` so subsequent runs stay fast incremental syncs.
  - Preserve explicit `"0"` values as `0`; omit keys on unworn days where the API omits the metric sub-object.
  - **In-progress sleep & partial-day rollup guards:** `parse_sleep(points, now_utc=...)` skips `inProgress` sleep records, short (`<240 min`) sessions ending within 90 minutes of fetch time, and short (`<180 min`) pre-dawn (`<06:00 IST`) fragments before `11:00 IST`. Day-long cumulative rollups (`steps`, `active-zone-minutes`, `total-calories`, `active-minutes`) cap at `yesterday_ist` before `22:00 IST` in `fetch_fitbit.py`, and `report.py` also excludes any incomplete `updated_at` IST day (`hour < 22`) from cumulative 7d averages while keeping completed overnight metrics (`hrv`, `rhr`, `sleep`, guardrails).
  - OAuth consent screen must remain **In Production** (personal unverified) with Authorized domain `ashrit-k.github.io`; apps left in **Testing** expire refresh tokens every 7 days.

## Visual & UI Design Guidelines (`index.html`)

- **Copy minimalism (zero filler):** Never put developer/pipeline/tech metadata (`report.py`, `vanilla SVG`, API names, cron schedules) in the UI, never place redundant regime/brand pills in the topbar, and never repeat what a chart title, legend, or tooltip already communicates. Every word on screen must earn its pixels.
- **Zero dependencies:** Keep `index.html` self-contained with vanilla SVG and vanilla JS. Do not add charting libraries, bundlers, or CSS frameworks.
- **Dark-first instrument panel:** Dark mode is always the default regardless of OS `prefers-color-scheme`; light mode is an explicit user override saved in `localStorage` (`tl-theme`). Use the high-contrast Bevel dark tokens (`--page: #080b10`, `--surface: #131a23`, `--raised: #1b2430`, `--ink: #f8fafc`, `--ink-2: #dce5ef`, `--muted: #a2b1c1`, `--edge: #2f3d4d`, `--rule: #4b5d70`) and CVD-validated jewel accents (`--series-1..6`, `--ramp-0..4`, `--good`, `--warn`, `--bad`, `--accent`, `--mono`).
- **Bevel-inspired clarity & iPhone-first responsive layout:**
  - Use circular-ring Hero cards (`4`-up desktop, `2×2` mobile), plain-English Recovery coaching verdict + composite pill, the 28-night **Organic Agate Corona** (`3B Sapphire → Glacier` CVD-safe asymmetric healthy-`μ` spectrum with `7d Caps: On`, `#3` **Organic Wave Ribbon** + gliding jewel, obsidian `#080c13` `color-scheme: only dark` inset, and WCAG AA `darkInk`/`lightInk` companion rows) with live `Z-score (σ) | Score (/10)` toggle (`localStorage` `tl-scale`) + Guardrails strip, interactive single-metric **Trend Explorer** (`HRV | Resting HR | Stability | HR Dip` × `σ | Raw` × `14D | 30D | 60D`), the 6-week **Volume Agate Corona** (`10` muscles × `6` weeks, two-sided RP Goldilocks extension of `3B Sapphire → Glacier`, `#3` Organic Wave Ribbon, obsidian `#080c13` stage, 10 interactive companion rows) paired above side-by-side `Anatomy map` + `Current block ramp`, and Waking-day split pill bars.
  - Render charts at 1:1 native-pixel container width via `svgFit` + `ResizeObserver` so typography never shrinks on `390px` iPhone screens; support tap-to-inspect (`pointerdown`) tooltips, `viewport-fit=cover` safe-area insets, and `44px` coarse-pointer touch targets.
- **Chart integrity:**
  - Reuse existing SVG helpers (`el`, `svg`, `svgFit`, `tipOn`, `yAxis`, `niceAxis`, `brokenPath`, `kpi`, `readout`, `legend`) and the single delegated `data-tip` tooltip.
  - **No dual-Y axes.** When comparing different units (e.g., cut pace vs. steps, lifting sets vs. HRV/RHR z-scores), use aligned stacked small multiples with separate scales.
  - Size dense horizontal gauges from the card's pixel width when a fixed viewBox would shrink labels in narrow grid columns.
  - Never hard-code narrative numbers in HTML; bind dynamic stats from `report.json`.
  - Wrap every panel render in `draw(id, fn)` so a missing metric degrades locally to `"data unavailable"` without breaking the rest of the page.
- **PIN unlock UX (Modern Web Guidance):**
  - Use the native `<dialog id="unlock-dialog" closedby="none">` opened via `showModal()`. Do not add `role="dialog"`, `aria-modal`, or `overflow: hidden` on `body`.
  - Keep both scroll-containment rules (`dialog:modal { overscroll-behavior: contain; }` and `dialog::backdrop { overflow: hidden; overscroll-behavior: contain; }`) and scope layout rules under `#unlock-dialog[open]`.
  - Use a single `<input type="password" inputmode="numeric" autocomplete="current-password" enterkeyhint="done">` with `font-size: max(1rem, 1em)` (prevents iOS Safari auto-zoom) and `min-height: 48px` (`52px` under `@media (pointer: coarse)`), positioned in the upper viewport so the iOS keypad never covers the Unlock button.

## Privacy, Secrets & Git Hygiene

- This repository is **public**. **Never** commit plaintext personal data (`fitbit.json`, `data/nutrition.json`, `.google_health_tokens.json`, `report.json`, `weights.json`, `history.json`, `measurements.json`, `stats.json`, `volume_stats.json`, `custom_exercises.json`, `chart*.png`).
- Always stage files explicitly by name — never run `git add .` or `git add -A` (local untracked nutrition files live in the same working tree).
- When `DASHBOARD_PIN` is set in GitHub Actions Secrets, `update.yml` publishes only `report.enc`, `fitbit.enc`, and static `muscle_map.json`.
- Required GitHub Repository Secrets: `LIFTOSAUR_TOKEN`, `DASHBOARD_PIN`, `GOOGLE_HEALTH_CLIENT_ID`, `GOOGLE_HEALTH_CLIENT_SECRET`, `GOOGLE_HEALTH_REFRESH_TOKEN`.

## Local Dev & Verification

- Use **`uv`** and `.venv` for all Python dependencies and commands (never bare `pip install` locally):
  ```bash
  uv pip install --python .venv/bin/python <package>
  ```
- Before committing any change, run:
  ```bash
  # 1. Full unit test suite
  .venv/bin/python -m pytest tests/ -q

  # 2. Check embedded JS syntax in index.html and v0.html
  for f in index.html v0.html; do
    .venv/bin/python -c "import re; m=re.search(r'<script>(.*)</script>', open('$f').read(), re.S); open('/tmp/fc.js','w').write(m.group(1))" && node --check /tmp/fc.js
  done && rm -f /tmp/fc.js
  ```
- If changing `crypto_store.py` or `decryptEnvelope()` in `index.html`, also run a Python → Node `crypto.webcrypto.subtle` decrypt round-trip test.
- Local preview: `python3 -m http.server 8000` and open `http://localhost:8000` (auto-detects `report.enc`; falls back to `report.json` if `report.enc` is absent).
