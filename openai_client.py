"""
OpenAI caption generation (title + description).

The run is analysed locally first (analysis.py): run type, warm-up / main set /
cool-down, splits, elevation and heart rate. The Strava description is built
from those numbers directly. OpenAI only writes the title, and sees a compact
summary of the analysis — no GPS data, no activity name, no personal name.
Heart rate is included only when the activity has it.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from openai import AsyncOpenAI

from analysis import RunAnalysis, analyze_run, fmt_pace, build_profile
from config import get_settings

logger = logging.getLogger(__name__)

MAX_TITLE_CHARS = 90

SYSTEM_PROMPT = """\
You are a running activity title writer. Write ONE title for a run.

Rules:
- The title MUST start with the exact run type you are given (e.g. "Tempo Run")
- After the run type, add a colon and a short structure tag or flavour, using
  only facts from the breakdown (e.g. "2K WU + 8K Tempo + 2K CD")
- Maximum 12 words in total
- No quotation marks, no emojis, no hashtags
- Never invent numbers; use only distances and paces that appear in the breakdown
- Motivational but not cheesy

Good examples:
  Tempo Run: 2K WU + 8K @ 4:25 + 2K CD
  Interval Session: 6×1K Strong, Jog Recoveries
  Long Run: 24K, Negative Split, Fast Finish
  Progression Run: 5:40 → 5:05/km
  Easy Run: 6K Sunday Morning Shakeout
  Hilly Run: 10K, 240 m Climbing
"""


@dataclass
class Caption:
    title: str
    description: str


# ── Helpers ───────────────────────────────────────────────────────────────────

def _compare_to_recent(activity: dict, recent_stats: list[dict]) -> str:
    """One line comparing this run to the athlete's recent runs."""
    distance_km = (activity.get("distance") or 0) / 1000
    moving_time = activity.get("moving_time") or 0
    if not recent_stats or distance_km <= 0:
        return "typical effort"

    avg_dist = sum(r["distance_km"] for r in recent_stats) / len(recent_stats)
    avg_time = sum(r["moving_time_seconds"] for r in recent_stats) / len(recent_stats)
    avg_pace = avg_time / avg_dist if avg_dist > 0 else 0
    pace = moving_time / distance_km

    notes: list[str] = []
    if distance_km > avg_dist * 1.2:
        notes.append("longer than usual")
    elif distance_km < avg_dist * 0.8:
        notes.append("shorter than usual")
    if pace > 0 and avg_pace > 0:
        if pace < avg_pace * 0.95:
            notes.append("faster than usual")
        elif pace > avg_pace * 1.05:
            notes.append("slower than usual")
    return ", ".join(notes) if notes else "typical effort"


def _build_prompt(activity: dict, analysis: RunAnalysis, recent_stats: list[dict]) -> str:
    start_local: str = activity.get("start_date_local", "")
    try:
        dt = datetime.fromisoformat(start_local.rstrip("Z"))
        when = f"{dt.strftime('%A')} {dt.strftime('%H:%M')}"
    except (ValueError, AttributeError):
        when = "unknown"

    distance_km = (activity.get("distance") or 0) / 1000
    moving_time = activity.get("moving_time") or 0
    avg_pace = fmt_pace(moving_time / distance_km) if distance_km > 0 else "unknown"

    return (
        f"Start: {when}\n"
        f"Average pace: {avg_pace}/km\n"
        f"Compared to recent runs: {_compare_to_recent(activity, recent_stats)}\n"
        f"{analysis.details}"
    )


def _fallback_title(analysis: RunAnalysis) -> str:
    """Deterministic title used when OpenAI fails or returns something unusable."""
    return f"{analysis.run_type}: {analysis.short}" if analysis.short else analysis.run_type


def _valid_title(title: str, analysis: RunAnalysis) -> bool:
    return (
        bool(title)
        and len(title) <= MAX_TITLE_CHARS
        and title.lower().startswith(analysis.run_type.lower())
    )


# ── Public API ────────────────────────────────────────────────────────────────

async def generate_caption(activity: dict, recent_stats: list[dict]) -> Caption:
    """
    Analyse the run and return a Caption (title + description).

    The description is always built from the local analysis. If OpenAI fails
    or returns an unusable title, a deterministic fallback title is used.
    """
    settings = get_settings()
    activity_id: Optional[int] = activity.get("id")
    analysis = analyze_run(
        activity,
        build_profile(
            settings.runner_10k_time,
            settings.easy_pace_from,
            settings.recovery_pace_from,
        ),
    )
    prompt = _build_prompt(activity, analysis, recent_stats)
    logger.info("Generating caption for activity %s (%s)", activity_id, analysis.run_type)
    logger.debug("Analysis:\n%s", prompt)

    client = AsyncOpenAI(api_key=settings.openai_api_key)

    try:
        response = await client.chat.completions.create(
            model=settings.openai_model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": f"Write a title for this run:\n\n{prompt}"},
            ],
            max_tokens=60,
            temperature=0.7,
        )
        title = (response.choices[0].message.content or "").strip().strip("\"'")

        if not _valid_title(title, analysis):
            logger.warning(
                "OpenAI title unusable (must start with %r, max %d chars); using fallback. Got: %r",
                analysis.run_type, MAX_TITLE_CHARS, title,
            )
            title = _fallback_title(analysis)
    except Exception as exc:  # noqa: BLE001
        logger.error("OpenAI error generating title for activity %s: %s", activity_id, exc)
        title = _fallback_title(analysis)
        logger.info("Using fallback title: %s", title)

    logger.info("Generated title: %s", title)
    return Caption(title=title, description=analysis.description)
