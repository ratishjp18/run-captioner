"""
Run analysis — turns Strava splits/laps into a run type and a structured breakdown.

Everything here is deterministic: the numbers in the Strava description come
from this module, never from the language model. The model only gets the
finished analysis and writes a short title around it.

Data used (all already part of the normal activity response — no extra API calls):
  - laps            (device laps; used when the athlete pressed the lap button,
                     e.g. interval reps)
  - streams         (second-by-second distance / time / altitude / heart rate —
                     the data behind Strava's pace graph; works for phone-recorded
                     runs too. Cut into 200 m segments)
  - splits_metric   (automatic 1 km splits; last-resort fallback)
  - average_heartrate / max_heartrate and per-split heart rate, when recorded
  - total_elevation_gain and per-split elevation

No GPS coordinates are read.
"""

from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Optional

# Any run longer than this is a Long Run (unless it is clearly an interval session
# or a tempo run with a cool-down).
LONG_RUN_KM = 10.0
# Minimum relative pace spread (p90 - p10) / median before we look for structure.
# Stream segments are noisier (GPS), so they need a bigger spread.
STRUCTURE_SPREAD = {"lap": 0.15, "km": 0.15, "stream": 0.22}
# Fast blocks shorter than this are treated as GPS noise (stream data only).
MIN_FAST_GROUP_KM = {"lap": 0.0, "km": 0.0, "stream": 0.25}
STREAM_SEGMENT_M = 200
# A set of laps counts as "auto km laps" if this share is ~1 km long.
AUTO_KM_SHARE = 0.7
SOURCE_NAMES = {"lap": "device laps", "stream": "pace stream, 200 m segments", "km": "km splits"}


# ── Formatting helpers ────────────────────────────────────────────────────────

def fmt_pace(seconds_per_km: float) -> str:
    total = int(round(seconds_per_km))
    return f"{total // 60}:{total % 60:02d}"


def fmt_duration(seconds: float) -> str:
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def fmt_dist(km: float) -> str:
    if km < 1:
        return f"{int(round(km * 1000 / 50) * 50)} m"
    text = f"{km:.1f}"
    return (text[:-2] if text.endswith(".0") else text) + " km"


def short_dist(km: float) -> str:
    if km < 1:
        return f"{int(round(km * 1000 / 50) * 50)}m"
    text = f"{km:.1f}"
    return (text[:-2] if text.endswith(".0") else text) + "K"


def _time_of_day(hour: int) -> str:
    if 5 <= hour < 12:
        return "Morning"
    if 12 <= hour < 17:
        return "Afternoon"
    if 17 <= hour < 21:
        return "Evening"
    return "Night"


# ── Data model ────────────────────────────────────────────────────────────────

@dataclass
class Unit:
    """One split or lap."""
    dist_km: float
    time_s: float
    elev: float                 # metres (net for splits, gain for laps)
    hr: Optional[float] = None

    @property
    def pace(self) -> float:
        return self.time_s / self.dist_km


@dataclass
class RunAnalysis:
    run_type: str       # e.g. "Tempo Run" — always the start of the title
    short: str          # compact structure, e.g. "2K WU + 8K Tempo + 2K CD"
    description: str    # full multi-line breakdown for the Strava description
    details: str        # same facts, formatted as input for the language model


def _agg(units: list[Unit]) -> tuple[float, float, float, Optional[float], float]:
    dist = sum(u.dist_km for u in units)
    time_s = sum(u.time_s for u in units)
    pace = time_s / dist if dist else 0.0
    weighted = [(u.hr, u.time_s) for u in units if u.hr]
    hr = (
        sum(h * w for h, w in weighted) / sum(w for _, w in weighted)
        if weighted else None
    )
    elev = sum(u.elev for u in units)
    return dist, time_s, pace, hr, elev


def _seg_line(label: str, units: list[Unit]) -> str:
    dist, _, pace, hr, elev = _agg(units)
    parts = [f"{label}: {fmt_dist(dist)} @ {fmt_pace(pace)}/km"]
    if hr:
        parts.append(f"HR {hr:.0f}")
    if abs(elev) >= 10:
        parts.append(f"{elev:+.0f} m")
    return ", ".join(parts)


# ── Building units from the activity ──────────────────────────────────────────

def _convert(rows: list[dict], elev_key: str) -> list[Unit]:
    units: list[Unit] = []
    for row in rows:
        dist_km = (row.get("distance") or 0) / 1000
        time_s = row.get("moving_time") or row.get("elapsed_time") or 0
        if dist_km <= 0 or time_s <= 0:
            continue
        units.append(
            Unit(
                dist_km=dist_km,
                time_s=float(time_s),
                elev=float(row.get(elev_key) or 0),
                hr=row.get("average_heartrate"),
            )
        )
    return units


def _units_from_streams(streams: dict) -> list[Unit]:
    """Cut the time/distance streams into ~200 m segments (stopped time excluded)."""
    def data(key: str) -> list:
        return (streams.get(key) or {}).get("data") or []

    time_s, dist_m = data("time"), data("distance")
    altitude, heart, moving = data("altitude"), data("heartrate"), data("moving")
    n = min(len(time_s), len(dist_m))
    if n < 10:
        return []

    def at(series: list, i: int, default=None):
        return series[i] if i < len(series) else default

    units: list[Unit] = []
    start_d = dist_m[0]
    start_alt = at(altitude, 0, 0.0) or 0.0
    acc_time = 0.0
    hr_sum = hr_weight = 0.0

    def close(end_i: int) -> None:
        nonlocal start_d, start_alt, acc_time, hr_sum, hr_weight
        seg_km = (dist_m[end_i] - start_d) / 1000
        if seg_km > 0 and acc_time > 0:
            units.append(
                Unit(
                    dist_km=seg_km,
                    time_s=acc_time,
                    elev=float((at(altitude, end_i, start_alt) or start_alt) - start_alt),
                    hr=(hr_sum / hr_weight) if hr_weight else None,
                )
            )
        start_d = dist_m[end_i]
        start_alt = at(altitude, end_i, start_alt) or start_alt
        acc_time = hr_sum = hr_weight = 0.0

    for i in range(1, n):
        # Cap gaps (auto-pause) and ignore time spent standing still.
        dt = min(time_s[i] - time_s[i - 1], 10)
        if moving and at(moving, i, True) is False:
            dt = 0
        acc_time += dt
        beat = at(heart, i)
        if beat and dt > 0:
            hr_sum += beat * dt
            hr_weight += dt
        if dist_m[i] - start_d >= STREAM_SEGMENT_M:
            close(i)

    if dist_m[n - 1] - start_d >= 100:
        close(n - 1)
    return units


def _build_units(activity: dict) -> tuple[list[Unit], str]:
    """
    Return (units, "lap" | "stream" | "km").
    Priority: device laps the athlete made > pace stream > automatic km splits.
    """
    laps = activity.get("laps") or []
    splits = activity.get("splits_metric") or []

    if len(laps) >= 3:
        near_km = sum(1 for lap in laps if 950 <= (lap.get("distance") or 0) <= 1050)
        if near_km / len(laps) < AUTO_KM_SHARE:
            units = _convert(laps, "total_elevation_gain")
            if len(units) >= 3:
                return units, "lap"

    streams = activity.get("streams")
    if streams:
        units = _units_from_streams(streams)
        if len(units) >= 4:
            return units, "stream"

    units = _convert(splits, "elevation_difference")
    if len(units) >= 2:
        return units, "km"

    units = _convert(laps, "total_elevation_gain")
    return units, "lap"


# ── Structure detection ───────────────────────────────────────────────────────

def _fast_groups(units: list[Unit], source: str) -> list[tuple[int, int]]:
    """
    Find contiguous blocks of clearly faster units. Returns [] when the run has
    no real pace structure (spread too small or too few units).
    """
    n = len(units)
    if n < 4:
        return []
    paces = [u.pace for u in units]
    ordered = sorted(paces)
    lo = ordered[int(0.1 * (n - 1))]
    hi = ordered[int(round(0.9 * (n - 1)))]
    if (hi - lo) / median(paces) < STRUCTURE_SPREAD[source]:
        return []

    threshold = (lo + hi) / 2
    fast = [p < threshold for p in paces]
    # A short trailing remainder (e.g. the last 0.2 km of a 1 km split series)
    # inherits its neighbour's label — its pace is too noisy to classify.
    typical = median(u.dist_km for u in units)
    if units[-1].dist_km < 0.5 * typical:
        fast[-1] = fast[-2]

    groups: list[tuple[int, int]] = []
    i = 0
    while i < n:
        if fast[i]:
            j = i
            while j < n and fast[j]:
                j += 1
            groups.append((i, j))
            i = j
        else:
            i += 1

    if source == "stream":
        # Ignore GPS blips, then bridge a short slow dip inside a long hard block
        # (a junction or a bend inside a tempo shouldn't become two "reps").
        groups = [g for g in groups if sum(u.dist_km for u in units[g[0]:g[1]]) >= MIN_FAST_GROUP_KM[source]]
        merged: list[tuple[int, int]] = []
        for g in groups:
            if merged:
                prev = merged[-1]
                gap = sum(u.dist_km for u in units[prev[1]:g[0]])
                prev_len = sum(u.dist_km for u in units[prev[0]:prev[1]])
                this_len = sum(u.dist_km for u in units[g[0]:g[1]])
                if gap < 0.3 and prev_len >= 2.0 and this_len >= 2.0:
                    merged[-1] = (prev[0], g[1])
                    continue
            merged.append(g)
        groups = merged
    return groups


def _split_by_midpoint(units: list[Unit], fractions: list[float]) -> list[list[Unit]]:
    """Group units into consecutive buckets by where their midpoint falls."""
    total = sum(u.dist_km for u in units)
    buckets: list[list[Unit]] = [[] for _ in range(len(fractions) + 1)]
    cum = 0.0
    for unit in units:
        mid = (cum + unit.dist_km / 2) / total
        idx = sum(1 for f in fractions if mid > f)
        buckets[idx].append(unit)
        cum += unit.dist_km
    return buckets


# ── Per-type builders ─────────────────────────────────────────────────────────

def _intervals(units: list[Unit], groups: list[tuple[int, int]]) -> tuple[str, list[str]]:
    reps = [units[a:b] for a, b in groups]
    recoveries = [units[groups[i][1]:groups[i + 1][0]] for i in range(len(groups) - 1)]
    warmup = units[:groups[0][0]]
    cooldown = units[groups[-1][1]:]

    rep_units = [u for rep in reps for u in rep]
    rep_dist = sum(_agg(rep)[0] for rep in reps) / len(reps)
    _, _, rep_pace, rep_hr, _ = _agg(rep_units)

    lines: list[str] = []
    short: list[str] = []
    if warmup:
        lines.append(_seg_line("Warm-up", warmup))
        short.append(f"{short_dist(_agg(warmup)[0])} WU")

    main = f"Main set: {len(reps)} × {fmt_dist(rep_dist)} @ {fmt_pace(rep_pace)}/km avg"
    if rep_hr:
        main += f", HR {rep_hr:.0f}"
    lines.append(main)
    short.append(f"{len(reps)}×{short_dist(rep_dist)}")
    if len(reps) <= 12:
        lines.append("  Reps: " + " · ".join(fmt_pace(_agg(rep)[2]) for rep in reps))

    rec_units = [u for rec in recoveries for u in rec]
    if rec_units:
        rec_dist = sum(_agg(rec)[0] for rec in recoveries) / len(recoveries)
        lines.append(
            f"  Recoveries: {len(recoveries)} × ~{fmt_dist(rec_dist)} "
            f"@ {fmt_pace(_agg(rec_units)[2])}/km"
        )

    if cooldown:
        lines.append(_seg_line("Cool-down", cooldown))
        short.append(f"{short_dist(_agg(cooldown)[0])} CD")
    return " + ".join(short), lines


def _tempo(units: list[Unit], group: tuple[int, int]) -> tuple[str, list[str]]:
    a, b = group
    warmup, block, cooldown = units[:a], units[a:b], units[b:]
    lines: list[str] = []
    short: list[str] = []
    if warmup:
        lines.append(_seg_line("Warm-up", warmup))
        short.append(f"{short_dist(_agg(warmup)[0])} WU")
    lines.append(_seg_line("Tempo", block))
    short.append(f"{short_dist(_agg(block)[0])} Tempo")
    if cooldown:
        lines.append(_seg_line("Cool-down", cooldown))
        short.append(f"{short_dist(_agg(cooldown)[0])} CD")
    return " + ".join(short), lines


def _long_run(units: list[Unit], groups: list[tuple[int, int]]) -> tuple[str, list[str]]:
    first, second = _split_by_midpoint(units, [0.5])
    _, _, p1, hr1, _ = _agg(first)
    _, _, p2, hr2, _ = _agg(second)
    lines = [_seg_line("1st half", first), _seg_line("2nd half", second)]

    diff = (p1 - p2) / p1  # positive = second half faster
    if diff >= 0.02:
        split = "negative split"
    elif diff <= -0.02:
        split = "positive split"
    else:
        split = "even split"
    lines[-1] += f"  ({split}, {abs(p1 - p2):.0f} s/km {'faster' if diff > 0 else 'slower'})" \
        if abs(diff) >= 0.02 else "  (even split)"

    short = [split]
    early, finish = _split_by_midpoint(units, [0.75])
    if early and finish:
        e_pace, f_pace = _agg(early)[2], _agg(finish)[2]
        if (e_pace - f_pace) / e_pace >= 0.04:
            lines.append(_seg_line("Fast finish", finish))
            short.append("fast finish")

    # A single hard block inside a long run (e.g. a tempo section) is worth naming.
    if len(groups) == 1:
        a, b = groups[0]
        block = units[a:b]
        if 0 < a and b < len(units) and _agg(block)[0] >= 3:
            lines.append(_seg_line("Fast block", block))
            short.append(f"{short_dist(_agg(block)[0])} fast block")

    if hr1 and hr2 and abs(hr2 - hr1) >= 3:
        lines.append(f"HR drift: {hr2 - hr1:+.0f} bpm from 1st to 2nd half")
    return ", ".join(short), lines


def _progression(units: list[Unit]) -> Optional[tuple[str, list[str]]]:
    thirds = _split_by_midpoint(units, [1 / 3, 2 / 3])
    if not all(thirds):
        return None
    paces = [_agg(t)[2] for t in thirds]
    if not (paces[0] > paces[1] > paces[2]) or (paces[0] - paces[2]) / paces[0] < 0.05:
        return None
    lines = [
        _seg_line("First third", thirds[0]),
        _seg_line("Middle third", thirds[1]),
        _seg_line("Last third", thirds[2]),
    ]
    short = f"{fmt_pace(paces[0])} → {fmt_pace(paces[2])}/km"
    return short, lines


def _parse_clock(text: str) -> Optional[int]:
    """'1:00:54' / '58:30' / '7:10' -> seconds, or None if blank/invalid."""
    try:
        parts = [int(p) for p in text.strip().split(":")]
    except ValueError:
        return None
    if not text.strip() or not 2 <= len(parts) <= 3 or any(p < 0 for p in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds if seconds > 0 else None


@dataclass
class PaceProfile:
    """The runner's own pace boundaries (seconds per km) for steady-run labels."""
    fast_below: Optional[float]      # faster than this -> Fast Run
    easy_from: Optional[float]       # slower than this (and < recovery) -> Easy Run
    recovery_from: Optional[float]   # slower than this -> Recovery Run


def build_profile(ten_k_time: str = "", easy_from: str = "", recovery_from: str = "") -> Optional[PaceProfile]:
    """
    Build pace boundaries from settings. A 10K time gives sensible defaults
    (Fast: within 3% of 10K pace, Easy from 15% slower, Recovery from 40% slower);
    explicit M:SS/km values override them. Returns None if nothing is set.
    """
    ten_k = _parse_clock(ten_k_time)
    ref = ten_k / 10 if ten_k else None
    easy = _parse_clock(easy_from)
    recovery = _parse_clock(recovery_from)
    if ref is None and easy is None and recovery is None:
        return None
    return PaceProfile(
        fast_below=ref * 1.03 if ref else None,
        easy_from=float(easy) if easy else (ref * 1.15 if ref else None),
        recovery_from=float(recovery) if recovery else (ref * 1.40 if ref else None),
    )


def _steady_label(distance_km: float, pace: float, gain: float, profile: Optional[PaceProfile] = None) -> str:
    per_km = gain / distance_km if distance_km else 0
    if gain >= 300 or per_km >= 20:
        return "Hilly Run"
    if profile and pace > 0:
        if profile.fast_below and pace < profile.fast_below:
            return "Fast Run"
        if profile.recovery_from and pace >= profile.recovery_from:
            return "Recovery Run"
        if profile.easy_from and pace < profile.easy_from:
            return "Moderate Run"
        return "Easy Run"
    if 0 < pace < 270:
        return "Fast Run"
    if 0 < pace < 330:
        return "Moderate Run"
    if pace > 420:
        return "Recovery Run"
    return "Easy Run"


# ── Public API ────────────────────────────────────────────────────────────────

def analyze_run(activity: dict, profile: Optional[PaceProfile] = None) -> RunAnalysis:
    distance_km = (activity.get("distance") or 0) / 1000
    moving_time = activity.get("moving_time") or 0
    gain = float(activity.get("total_elevation_gain") or 0)
    avg_pace = moving_time / distance_km if distance_km > 0 else 0.0
    avg_hr = activity.get("average_heartrate")
    max_hr = activity.get("max_heartrate")

    units, source = _build_units(activity)
    groups = _fast_groups(units, source)
    total_km = sum(u.dist_km for u in units) or distance_km

    # Pick the run type. Order matters: intervals, then tempo (when it has a
    # cool-down), then long run, then the rest.
    run_type = ""
    short = ""
    body: list[str] = []

    tempo_block = (
        len(groups) == 1
        and groups[0][0] > 0
        and 0.25 * total_km <= _agg(units[groups[0][0]:groups[0][1]])[0] <= 0.85 * total_km
    )
    is_long = distance_km > LONG_RUN_KM and bool(units)
    # On a long run, a hard block that runs to the very end is a fast finish,
    # not a tempo session — only a block followed by a cool-down counts as tempo.
    tempo_ok = tempo_block and (not is_long or groups[0][1] < len(units))

    if len(groups) >= 2 and all(_agg(units[a:b])[0] <= 0.4 * total_km for a, b in groups):
        run_type = "Interval Session"
        short, body = _intervals(units, groups)
    elif tempo_ok:
        run_type = "Tempo Run"
        short, body = _tempo(units, groups[0])
    elif is_long:
        run_type = "Long Run"
        short, body = _long_run(units, groups)
        short = f"{short_dist(distance_km)}, {short}"
    else:
        progression = _progression(units) if units and not groups else None
        if progression:
            run_type = "Progression Run"
            short, body = progression
        else:
            run_type = _steady_label(distance_km, avg_pace, gain, profile)
            try:
                dt = datetime.fromisoformat((activity.get("start_date_local") or "").rstrip("Z"))
                when = f" {dt.strftime('%A')} {_time_of_day(dt.hour)}"
            except ValueError:
                when = ""
            short = f"{short_dist(distance_km)}{when}"

    header = (
        f"{run_type} • {fmt_dist(distance_km)} • {fmt_duration(moving_time)} "
        f"• {fmt_pace(avg_pace)}/km avg"
    )
    footer: list[str] = []
    if gain >= 10:
        footer.append(f"Elevation: +{gain:.0f} m")
        climbs = [(i, u.elev) for i, u in enumerate(units, 1) if u.elev >= 8]
        if source == "km" and climbs and (gain >= 150 or gain / max(distance_km, 0.1) >= 15):
            idx, elev = max(climbs, key=lambda c: c[1])
            footer.append(f"Steepest km: #{idx} ({elev:+.0f} m)")
    if avg_hr:
        hr_line = f"HR: avg {avg_hr:.0f}"
        if max_hr:
            hr_line += f", max {max_hr:.0f}"
        footer.append(hr_line + " bpm")

    lines = [header, *body, *footer]
    description = "\n".join(lines)
    details = (
        f"Run type: {run_type}\n"
        f"Structure: {short}\n"
        f"Breakdown (source: {SOURCE_NAMES[source]}):\n"
        + "\n".join(lines[1:])
    )
    return RunAnalysis(run_type=run_type, short=short, description=description, details=details)
