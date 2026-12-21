"""First-session onboarding (backlog 2.4): consent, data audit, interview queue.

`coach_brief.onboarding` appears while the athlete has no coach-written event on
the calendar (no `coach-` external id and no `role:` tag in the fetched window).
It carries what the model needs to run the "Get started" routine without
re-deriving anything: the consent points, a data audit from what Intervals
already holds, and the interview questions the data does not answer, in order.
Writing the first week (sessions with a `role`) ends it.

No number here is a coaching threshold: the audit only counts what is there.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, timedelta
from typing import Any

from ..models import ActivitySummary, Event, SportSettings, Wellness
from .athlete_state_compute import parse_iso_date
from .data_quality import is_strava_stub

COACH_EXTERNAL_ID_PREFIX = "coach-"  # same prefix tools/event_management.py writes
_ROLE_TAG_PREFIX = "role:"
_RIDE_TYPES = frozenset({"Ride", "VirtualRide", "GravelRide", "MountainBikeRide"})


def is_new_to_coach(events: list[Event]) -> bool:
    """No event the coach wrote is on the calendar in the fetched window."""
    for event in events:
        if (event.external_id or "").startswith(COACH_EXTERNAL_ID_PREFIX):
            return False
        if any(tag.startswith(_ROLE_TAG_PREFIX) for tag in event.tags or []):
            return False
    return True


def data_audit(
    *,
    activities: list[ActivitySummary],
    wellness: list[Wellness],
    settings: list[SportSettings],
    today: date,
    lookback_days: int,
) -> dict[str, Any]:
    """What Intervals already holds, counted over the lookback window."""
    start = today - timedelta(days=lookback_days)
    window = [a for a in activities if start <= parse_iso_date(a.start_date_local) <= today]
    stubs = [a for a in window if is_strava_stub(a)]
    usable = [a for a in window if not is_strava_stub(a)]
    sports = Counter(a.type or "Other" for a in usable)
    rides = [a for a in usable if a.type in _RIDE_TYPES]
    this_monday = today - timedelta(days=today.weekday())
    trained_weeks = {
        parse_iso_date(a.start_date_local)
        - timedelta(days=parse_iso_date(a.start_date_local).weekday())
        for a in usable
        if (a.icu_training_load or 0) > 0 or (a.moving_time or 0) > 0
    }
    days = [w for w in wellness if w.id and start.isoformat() <= w.id <= today.isoformat()]

    audit: dict[str, Any] = {
        "window_days": lookback_days,
        "history": {
            "activities": len(usable),
            "weeks_with_training": len({w for w in trained_weeks if w < this_monday}),
            "sports": dict(sports.most_common()),
        },
        "power": {
            "rides": len(rides),
            "with_power": sum(
                1 for a in rides if a.average_watts is not None or a.normalized_power is not None
            ),
        },
        "heart_rate": {
            "activities": len(usable),
            "with_hr": sum(1 for a in usable if a.average_heartrate is not None),
        },
        "wellness_days": {
            "days": len(days),
            "hrv": sum(1 for w in days if w.hrv is not None or w.hrv_sdnn is not None),
            "sleep": sum(1 for w in days if w.sleep_secs is not None or w.sleep_score is not None),
            "resting_hr": sum(1 for w in days if w.resting_hr is not None),
        },
        "thresholds": _thresholds(settings, set(sports)),
    }
    if usable:
        audit["history"]["first_activity"] = min(
            parse_iso_date(a.start_date_local) for a in usable
        ).isoformat()
    if stubs:
        audit["strava_only"] = {
            "activities": len(stubs),
            "note": "Strava-synced activities reach the API as empty stubs; connect the "
            "device to Intervals.icu directly so they count.",
        }
    return audit


def _thresholds(settings: list[SportSettings], active_types: set[str]) -> dict[str, Any]:
    """Configured thresholds per sport setting, and active sports that have none."""
    configured: dict[str, dict[str, Any]] = {}
    for setting in settings:
        if not setting.type:
            continue
        values = {
            "ftp": setting.ftp,
            "lthr": setting.fthr,
            "threshold_pace": setting.pace_threshold,
            "swim_threshold": setting.swim_threshold,
        }
        present = {k: v for k, v in values.items() if v is not None}
        if present:
            configured[setting.type] = present
    families = {_family(t) for t in active_types}
    missing = sorted(f for f in families if f and f not in configured)
    result: dict[str, Any] = {"set": configured}
    if missing:
        result["missing_for"] = missing
    return result


def _family(activity_type: str) -> str | None:
    if activity_type in _RIDE_TYPES:
        return "Ride"
    if activity_type in ("Run", "VirtualRun", "TrailRun"):
        return "Run"
    if activity_type in ("Swim", "OpenWaterSwim"):
        return "Swim"
    return None


def interview_questions(
    *,
    audit: dict[str, Any],
    has_goal: bool,
    weekly_hours: dict[str, Any] | None,
) -> list[dict[str, str]]:
    """The questions the data does not answer, in the order to ask them, one per turn."""
    questions: list[dict[str, str]] = []
    if not has_goal:
        questions.append(
            {
                "id": "goal",
                "ask": "What are you training for: a race (name, date, A/B/C) or a focus "
                "such as general fitness?",
                "store": "calendar: RACE_A/B/C event, or a NOTE named 'Focus: ...'",
            }
        )
    time_ask = "How many hours a week can you train, and on which days?"
    if weekly_hours and weekly_hours.get("median") is not None:
        time_ask = (
            f"Your recent weeks run about {weekly_hours['median']:g} h "
            f"({weekly_hours['min']:g}-{weekly_hours['max']:g}). Is that what you have, "
            "and on which days?"
        )
    questions.append({"id": "time", "ask": time_ask, "store": "chat memory"})
    questions.append(
        {
            "id": "fixed_sessions",
            "ask": "Any sessions fixed in your week (group ride, club run, a class)?",
            "store": "calendar when the week is planned; the pattern in chat memory",
        }
    )
    questions.append(
        {
            "id": "health",
            "ask": "Any injury, illness or health condition I should plan around "
            "(pregnancy included), and are you 18 or over?",
            "store": "chat memory; a current injury or illness becomes an INJURED / SICK event",
        }
    )
    kit: list[str] = []
    power = audit["power"]
    if not power["with_power"]:
        kit.append("a power meter")
    if not audit["heart_rate"]["with_hr"]:
        kit.append("a heart-rate strap")
    kit.append("an indoor trainer or treadmill")
    questions.append(
        {
            "id": "equipment",
            "ask": f"Do you have {', '.join(kit[:-1]) + ' or ' if len(kit) > 1 else ''}{kit[-1]}?",
            "store": "chat memory",
        }
    )
    return questions


def onboarding_block(
    *,
    events: list[Event],
    activities: list[ActivitySummary],
    wellness: list[Wellness],
    settings: list[SportSettings],
    today: date,
    lookback_days: int,
    has_goal: bool,
    weekly_hours: dict[str, Any] | None,
    privacy_url: str | None,
) -> dict[str, Any] | None:
    """`coach_brief.onboarding` for an athlete the coach has not planned for yet."""
    if not is_new_to_coach(events):
        return None
    audit = data_audit(
        activities=activities,
        wellness=wellness,
        settings=settings,
        today=today,
        lookback_days=lookback_days,
    )
    consent: dict[str, Any] = {
        "not_medical": "A training aid, not a medical service: say this once.",
        "stored": "Intervals.icu stays the record: what the coach writes are calendar "
        "events and logs the athlete can edit or delete. The server keeps no copy of "
        "their training, only an encrypted sign-in token when they signed in with "
        "Intervals.icu.",
        "ai": "What the coach reads goes to the AI assistant in this chat, under that "
        "provider's terms.",
        "memory": "Answers about goals, time, health and kit stay in the chat client's "
        "memory, not in Intervals.icu; they can delete them there.",
    }
    if privacy_url:
        consent["privacy_url"] = privacy_url
    return {
        "consent": consent,
        "audit": audit,
        "questions": interview_questions(audit=audit, has_goal=has_goal, weekly_hours=weekly_hours),
        "ends_when": "the first week is written with `role` on its sessions",
    }
