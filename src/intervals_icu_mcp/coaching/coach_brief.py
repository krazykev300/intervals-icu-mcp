"""Deterministic coach brief for `icu_get_athlete_state` (no HTTP).

Applies the methodology tables to this athlete's numbers so every chat starts
from the same prescription: phase, intensity distribution, ramp tier, next
week's load target, today's call, and an ordered to-do list. The model
explains and schedules; it does not re-derive these numbers.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from typing import Any, cast

from ..models import ActivitySummary, Event
from .athlete_state_compute import parse_iso_date
from .methodology import (
    BRIEF_WINDOWS_DAYS,
    CTL_WEEK_GAIN_FACTOR,
    DISTRIBUTION_MODELS,
    HARD_SESSION_INTENSITY_FACTOR,
    HARD_SESSIONS_PER_WEEK,
    KB_VERSION,
    LONG_RUN_SPIKE,
    POST_A_RECOVERY_LOAD_PCT,
    RAMP,
    RAMP_SELECTION,
    RAMP_WEEK_OVER_WEEK_MAX,
    RECOVERY_WEEK_RATIO,
    RETURN_FROM_BREAK,
    TAPER_WEEK_LOAD_PCT,
    TSB_EXCURSION_THRESHOLD,
    UNLOGGED_BREAK_ZERO_WEEKS_MIN,
    WEEKLY_TARGET_BAND,
)
from .weather import weather_flag_lines

_TIERS = ("conservative", "standard", "aggressive")
_AWAY_CATEGORIES = ("HOLIDAY", "SICK", "INJURED")
_AWAY_WINDOW_DAYS = BRIEF_WINDOWS_DAYS["away_ahead"]
_BREAK_CATEGORIES = ("SICK", "INJURED")
_RETURN_LOOKBACK_DAYS = BRIEF_WINDOWS_DAYS["return_after_end"]
# A "Focus: ..." NOTE with no end date stops the A-race question for this long.
FOCUS_NOTE_DAYS = 120
FOCUS_PREFIX = "focus:"
# The weekly note is a NOTE named "Week: <purpose>" inside the Monday-Sunday week.
WEEK_NOTE_PREFIX = "week:"
MAX_TODAY_FLAGS = 2
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_RUN_TYPES = frozenset({"Run", "VirtualRun", "TrailRun"})
ENGINE_VERSION = "1.3.0"


def intensity_factor(value: float | None) -> float | None:
    """Normalize Intervals intensity to a fraction (the API sends percent, e.g. 81.0)."""
    if value is None:
        return None
    return round(value / 100.0, 3) if value > 2.0 else round(value, 3)


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def completed_week_loads(activities: list[ActivitySummary], today: date) -> list[dict[str, Any]]:
    """Load per completed ISO week (oldest first), zero-filled, current week excluded."""
    this_week = _week_start(today)
    by_week: dict[date, float] = defaultdict(float)
    for activity in activities:
        day = parse_iso_date(activity.start_date_local)
        week = _week_start(day)
        if week < this_week:
            by_week[week] += float(activity.icu_training_load or 0)
    if not by_week:
        return []
    week = min(by_week)
    series: list[dict[str, Any]] = []
    while week < this_week:
        series.append({"week_start": week.isoformat(), "load": round(by_week.get(week, 0.0))})
        week += timedelta(days=7)
    return series


def weeks_since_recovery(loads: list[float]) -> int:
    """Completed weeks since the last recovery week (the whole window if none found)."""
    count = 0
    for index in range(len(loads) - 1, -1, -1):
        prior = loads[max(0, index - 3) : index]
        if len(prior) >= 2:
            prior_mean = sum(prior) / len(prior)
            if prior_mean > 0 and loads[index] <= RECOVERY_WEEK_RATIO * prior_mean:
                return count
        count += 1
    return count


def select_ramp_tier(tolerance: dict[str, Any], readiness_state: str | None) -> dict[str, Any]:
    """Pick conservative / standard / aggressive from empirical TSB tolerance."""
    excursions = int(tolerance.get("excursions_below_-25") or 0)
    recover = tolerance.get("median_days_to_recover")
    min_tsb = tolerance.get("min_observed")
    aggressive = RAMP_SELECTION["aggressive"]
    if recover is not None and recover > RAMP_SELECTION["conservative_if_recover_days_over"]:
        tier, why = "conservative", f"median {recover:g} days to recover from deep fatigue"
    elif (
        excursions >= aggressive["excursions_min"]
        and recover is not None
        and recover <= aggressive["median_days_to_recover_max"]
    ):
        tier = "aggressive"
        why = f"{excursions} excursions below -25 TSB, median recovery {recover:g} days"
    elif min_tsb is not None and min_tsb <= RAMP_SELECTION["standard_if_min_tsb_at_or_below"]:
        tier, why = "standard", f"min observed TSB {min_tsb:g}"
    else:
        tier, why = RAMP_SELECTION["default"], "no history of absorbing deep fatigue"
    if readiness_state == "red" and tier != "conservative":
        tier = _TIERS[_TIERS.index(tier) - 1]
        why += "; dropped one tier for red readiness"
    return {"tier": tier, "ctl_per_week": RAMP["ctl_per_week"][tier], "why": why}


def select_distribution(median_weekly_hours: float | None, phase: str | None) -> dict[str, Any]:
    """Intensity distribution from observed weekly hours."""
    if median_weekly_hours is None:
        return {}
    hours = median_weekly_hours
    floors: dict[str, float] = DISTRIBUTION_MODELS["min_weekly_hours"]
    model = next((name for name, floor in floors.items() if hours >= floor), "threshold")
    shares = DISTRIBUTION_MODELS["shares"][model]
    result: dict[str, Any] = {
        "model": model,
        "time_share": {
            "z1_easy": shares["z1"],
            "z2_tempo_threshold": shares["z2"],
            "z3_vo2_plus": shares["z3"],
        },
        "based_on_median_weekly_hours": round(hours, 1),
    }
    if model == "polarized":
        result["alternative"] = "pyramidal if training is recreational rather than competitive"
    return result


def _hard_sessions(phase: str | None, recovery_week: bool, hours: float | None) -> int:
    rule = HARD_SESSIONS_PER_WEEK
    if phase == "recovery":
        return int(rule["post_a_recovery"])
    if recovery_week:
        return int(rule["recovery_week"])
    if phase in ("build", "peak") and hours is not None and hours >= rule["high_volume_hours_min"]:
        return int(rule["high_volume"])
    return int(rule["default"])


def _a_race(
    events: list[Event], today: date
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(next future RACE_A, most recent past RACE_A)."""
    nxt: dict[str, Any] | None = None
    last: dict[str, Any] | None = None
    for event in events:
        if event.category != "RACE_A":
            continue
        day = parse_iso_date(event.start_date_local)
        item = {"id": event.id, "name": event.name, "date": day.isoformat()}
        if day >= today:
            if nxt is None or day.isoformat() < nxt["date"]:
                nxt = {**item, "days_out": (day - today).days}
        elif last is None or day.isoformat() > last["date"]:
            last = {**item, "days_ago": (today - day).days}
    return nxt, last


def _event_span(event: Event) -> tuple[date, date]:
    start = parse_iso_date(event.start_date_local)
    end = parse_iso_date(event.end_date_local) if event.end_date_local else start
    # Intervals stores ranged events with an exclusive midnight end.
    if end > start and event.end_date_local and "T00:00" in event.end_date_local:
        end -= timedelta(days=1)
    return start, max(start, end)


def training_focus(events: list[Event], today: date) -> dict[str, Any] | None:
    """Active `Focus: ...` NOTE: the athlete's stated goal when there is no A-race."""
    best: dict[str, Any] | None = None
    for event in events:
        if event.category != "NOTE" or not event.name:
            continue
        if not event.name.strip().lower().startswith(FOCUS_PREFIX):
            continue
        start = parse_iso_date(event.start_date_local)
        if event.end_date_local:
            until = _event_span(event)[1]
        else:
            until = start + timedelta(days=FOCUS_NOTE_DAYS)
        if not start <= today <= until:
            continue
        item = {"id": event.id, "name": event.name.strip(), "since": start.isoformat()}
        item["review_by"] = until.isoformat()
        if best is None or item["since"] > best["since"]:
            best = item
    return best


def week_notes(events: list[Event], today: date) -> dict[str, Any]:
    """The `Week: ...` NOTE for this week and next week, when there is one.

    Matched by name prefix anywhere in the Monday-Sunday week, so a note the
    athlete moved a day still counts. ATP-generated week notes have their own
    names and are not matched. With several, the newest id wins and the rest
    are listed so the coach can remove duplicates.
    """
    this_monday = _week_start(today)
    weeks = {"this_week": this_monday, "next_week": this_monday + timedelta(days=7)}
    found: dict[str, list[Event]] = {key: [] for key in weeks}
    for event in events:
        if event.category != "NOTE" or not event.name:
            continue
        if not event.name.strip().lower().startswith(WEEK_NOTE_PREFIX):
            continue
        monday = _week_start(parse_iso_date(event.start_date_local))
        for key, start in weeks.items():
            if monday == start:
                found[key].append(event)
    result: dict[str, Any] = {}
    for key, matches in found.items():
        if not matches:
            continue
        matches.sort(key=lambda e: e.id, reverse=True)
        note = matches[0]
        item: dict[str, Any] = {
            "id": note.id,
            "name": note.name.strip() if note.name else note.name,
            "date": parse_iso_date(note.start_date_local).isoformat(),
        }
        if len(matches) > 1:
            item["duplicate_ids"] = [e.id for e in matches[1:]]
        result[key] = item
    return result


def sync_errors(events: list[Event], today: date) -> list[dict[str, Any]]:
    """Planned sessions from today on whose push to a device service failed."""
    items: list[dict[str, Any]] = []
    for event in events:
        if event.category != "WORKOUT" or not event.push_errors:
            continue
        day = parse_iso_date(event.start_date_local)
        if day < today:
            continue
        errors = [
            {key: err[key] for key in ("service", "message", "date") if err.get(key)}
            for err in event.push_errors
        ]
        items.append(
            {
                "id": event.id,
                "name": event.name,
                "date": day.isoformat(),
                "days_out": (day - today).days,
                "errors": errors,
            }
        )
    items.sort(key=lambda i: (i["date"], i["id"]))
    return items


def _sync_error_line(item: dict[str, Any]) -> str:
    services = sorted({e["service"] for e in item["errors"] if e.get("service")})
    where = " / ".join(services) if services else "the device service"
    when = "today" if item["days_out"] == 0 else f"on {item['date']}"
    message = next((e["message"] for e in item["errors"] if e.get("message")), None)
    reason = f" ({message})" if message else ""
    return (
        f"{item['name']} {when} did not reach {where}{reason}: it will not be on the "
        "device unless it is sent again or loaded by hand."
    )


def away_days(events: list[Event], today: date) -> list[dict[str, Any]]:
    """HOLIDAY / SICK / INJURED events overlapping the next two weeks."""
    horizon = today + timedelta(days=_AWAY_WINDOW_DAYS)
    items: list[dict[str, Any]] = []
    for event in events:
        if event.category not in _AWAY_CATEGORIES:
            continue
        start, end = _event_span(event)
        if end < today or start > horizon:
            continue
        item: dict[str, Any] = {
            "category": event.category,
            "name": event.name,
            "start": start.isoformat(),
            "end": end.isoformat(),
        }
        if event.training_availability:
            item["training_availability"] = event.training_availability
        if event.max_training_time is not None:
            item["max_training_seconds"] = event.max_training_time
        if event.can_train_sports:
            item["can_train_sports"] = event.can_train_sports
        items.append(item)
    items.sort(key=lambda i: i["start"])
    return items


def recent_break(
    events: list[Event], weeks: list[dict[str, Any]], today: date
) -> dict[str, Any] | None:
    """Latest SICK / INJURED window that ended in the last two weeks, with its return rule.

    Days missed pick the rule in RETURN_FROM_BREAK. The rebuild lasts one week
    per week missed (rounded up) and climbs linearly from the first-week share
    back to 100% of the last full week before the break.
    """
    latest: tuple[date, date, Event] | None = None
    for event in events:
        if event.category not in _BREAK_CATEGORIES:
            continue
        start, end = _event_span(event)
        if not 1 <= (today - end).days <= _RETURN_LOOKBACK_DAYS:
            continue
        if latest is None or end > latest[1]:
            latest = (start, end, event)
    if latest is None:
        return None
    start, end, event = latest
    item: dict[str, Any] = {"category": event.category, "name": event.name}
    before = [w for w in weeks if date.fromisoformat(w["week_start"]) + timedelta(days=7) <= start]
    return _with_return_rule(item, start, end, today, before[-1]["load"] if before else None)


def unlogged_break(
    activities: list[ActivitySummary], weeks: list[dict[str, Any]], today: date
) -> dict[str, Any] | None:
    """A run of zero-load weeks with no SICK / INJURED event, read as a break.

    The latest run of at least UNLOGGED_BREAK_ZERO_WEEKS_MIN completed weeks
    with no load, after a week that had load. The break runs from the day after
    the last loaded day before it to the day before the first loaded day after
    it (yesterday while none has followed), and takes the same return rule as a
    logged window. Without this, three empty weeks leave the 1.3x cap with no
    reference week and the CTL target applies in full.
    """
    loads = [w["load"] for w in weeks]
    run: tuple[int, int] | None = None
    index = 0
    while index < len(loads):
        if loads[index] > 0:
            index += 1
            continue
        first = index
        while index < len(loads) and loads[index] <= 0:
            index += 1
        if index - first >= UNLOGGED_BREAK_ZERO_WEEKS_MIN and any(w > 0 for w in loads[:first]):
            run = (first, index - 1)
    if run is None:
        return None
    run_start = date.fromisoformat(weeks[run[0]]["week_start"])
    run_end = date.fromisoformat(weeks[run[1]]["week_start"]) + timedelta(days=7)
    loaded = sorted(
        {parse_iso_date(a.start_date_local) for a in activities if (a.icu_training_load or 0) > 0}
    )
    last_before = max(d for d in loaded if d < run_start)
    after = [d for d in loaded if d >= run_end]
    start = last_before + timedelta(days=1)
    end = after[0] - timedelta(days=1) if after else today - timedelta(days=1)
    if not 1 <= (today - end).days <= _RETURN_LOOKBACK_DAYS:
        return None
    full_before = [
        w["load"]
        for w in weeks
        if date.fromisoformat(w["week_start"]) + timedelta(days=7) <= start and w["load"] > 0
    ]
    pre_break = full_before[-1] if full_before else loads[run[0] - 1]
    item: dict[str, Any] = {
        "category": "BREAK",
        "name": "No load recorded",
        "logged": False,
        "zero_load_weeks": run[1] - run[0] + 1,
    }
    return _with_return_rule(item, start, end, today, pre_break)


def _with_return_rule(
    item: dict[str, Any], start: date, end: date, today: date, pre_break_load: float | None
) -> dict[str, Any]:
    """Add the RETURN_FROM_BREAK rule for a break from `start` to `end` (inclusive)."""
    days_missed = (end - start).days + 1
    item.update(
        {
            "start": start.isoformat(),
            "end": end.isoformat(),
            "days_missed": days_missed,
            "days_since_end": (today - end).days,
        }
    )
    if days_missed <= RETURN_FROM_BREAK["resume_plan_days_missed_max"]:
        item["rule"] = "resume_plan"
        item["in_rebuild"] = False
        return item
    tier = "short" if days_missed <= RETURN_FROM_BREAK["short"]["days_missed_max"] else "long"
    rule = RETURN_FROM_BREAK[tier]
    rebuild_weeks = -(-days_missed // 7)
    week_index = (today - end - timedelta(days=1)).days // 7
    first_pct = rule["first_week_load_pct"]
    item.update(
        {
            "rule": tier,
            "first_week_load_pct": first_pct,
            "easy_days_first": rule["easy_days_first"],
            "rebuild_weeks": rebuild_weeks,
            "rebuild_until": (end + timedelta(days=7 * rebuild_weeks)).isoformat(),
            "in_rebuild": week_index < rebuild_weeks,
        }
    )
    if pre_break_load is not None and item["in_rebuild"]:
        item["pre_break_week_load"] = pre_break_load
        item["this_rebuild_week"] = week_index + 1
        item["this_week_load_pct"] = round(
            first_pct + (100 - first_pct) * week_index / rebuild_weeks
        )
    return item


def today_flags(
    *,
    brief: dict[str, Any],
    ftp_check: dict[str, Any] | None,
    gaps: list[dict[str, str]] | None,
) -> dict[str, list[str]]:
    """Rank flags for a daily answer: the top two go in `flags`, the rest wait.

    Order: a session today or tomorrow that never reached the device, then
    things that change this week's plan, then settings that skew load numbers,
    then logging gaps, then later sync failures.
    """
    ranked: list[str] = []
    unsynced: list[dict[str, Any]] = brief.get("sync_errors", [])
    ranked.extend(_sync_error_line(item) for item in unsynced if item["days_out"] <= 1)
    phase: dict[str, Any] = brief.get("phase", {})
    races: list[dict[str, Any]] = phase.get("b_c_races_within_14d", [])
    for race in races:
        ranked.append(
            f"{race['category']} {race['name']} in {race['days_out']} days ({race['date']})."
        )
    spikes: list[dict[str, Any]] = brief.get("long_run_spikes", [])
    for spike in spikes:
        ranked.append(
            f"Planned run {spike['name']} on {spike['date']} is {spike['ratio']:g}x the longest "
            "run of the last 30 days: shorten it or build to it."
        )
    ranked.extend(weather_flag_lines(brief.get("weather"), parse_iso_date(brief["today"]["date"])))
    load: dict[str, Any] = brief.get("load", {})
    target: dict[str, Any] = load.get("next_week_target") or {}
    if load.get("recovery_week_due") and target:
        low, high = target["range"]
        ranked.append(f"Recovery week due next week: about {target['load']} load ({low}-{high}).")
    if target.get("warning"):
        ranked.append(f"Next week's target is {target['warning']}.")
    if ftp_check and ftp_check.get("verdict") in ("raise", "lower"):
        looks = "low" if ftp_check["verdict"] == "raise" else "high"
        ranked.append(
            f"FTP setting {ftp_check['setting']} W looks {looks}: "
            f"estimate {ftp_check['estimate']} W ({ftp_check['estimate_source']}); zones and "
            "load are computed from the setting."
        )
    for gap in gaps or []:
        if gap.get("field") == "readiness.subjective":
            ranked.append(
                "How-you-feel wellness fields are empty: offer to log them after the session."
            )
    ranked.extend(_sync_error_line(item) for item in unsynced if item["days_out"] > 1)
    result = {"flags": ranked[:MAX_TODAY_FLAGS]}
    if ranked[MAX_TODAY_FLAGS:]:
        result["flags_more"] = ranked[MAX_TODAY_FLAGS:]
    return result


def _today_block(
    events: list[Event],
    activities: list[ActivitySummary],
    today: date,
    readiness_state: str | None,
    tsb: float | None,
) -> dict[str, Any]:
    planned: list[dict[str, Any]] = []
    hard = False
    for event in events:
        if event.category != "WORKOUT" or parse_iso_date(event.start_date_local) != today:
            continue
        item: dict[str, Any] = {"id": event.id, "name": event.name}
        if event.type:
            item["type"] = event.type
        if event.icu_training_load:
            item["planned_load"] = event.icu_training_load
        factor = intensity_factor(event.icu_intensity)
        if factor is not None:
            item["intensity_factor"] = round(factor, 2)
            hard = hard or factor >= HARD_SESSION_INTENSITY_FACTOR
        planned.append(item)
    done = [
        a.name or a.type or "activity"
        for a in activities
        if parse_iso_date(a.start_date_local) == today
    ]

    if readiness_state == "red":
        action = "recovery_or_rest"
        why = "red readiness: easy spin or rest; move any key session, do not delete it"
    elif readiness_state == "amber":
        if hard:
            action = "swap_hard_for_endurance"
            why = "amber readiness and a hard session planned: swap with the nearest easy day"
        else:
            action = "proceed_easy_only"
            why = "amber readiness: planned easy work is fine; add no intensity"
    elif readiness_state == "green":
        action, why = "proceed_as_planned", "green readiness"
    else:
        action = "ask_before_intensity"
        why = (
            "no HRV or sleep for today yet: ask how they slept and feel before "
            "approving a hard session; easy work is fine"
        )
    if tsb is not None and tsb < TSB_EXCURSION_THRESHOLD and action == "proceed_as_planned":
        why += f"; TSB {tsb:g} is below {TSB_EXCURSION_THRESHOLD:g}, keep an easy day close"

    block: dict[str, Any] = {
        "date": today.isoformat(),
        "weekday": _WEEKDAYS[today.weekday()],
        "week_start_monday": _week_start(today).isoformat(),
        "next_monday": (_week_start(today) + timedelta(days=7)).isoformat(),
        "readiness_state": readiness_state or "not_requested",
        "action": action,
        "why": why,
        "planned": planned,
    }
    if done:
        block["already_done"] = done
    return block


def long_run_spikes(
    events: list[Event], activities: list[ActivitySummary], today: date
) -> list[dict[str, Any]]:
    """Planned runs longer than LONG_RUN_SPIKE x the longest recent run.

    Compares distance when both sides have it, else moving time. No runs in the
    window means nothing to compare against, so nothing is flagged.
    """
    window_start = today - timedelta(days=int(LONG_RUN_SPIKE["window_days"]))
    recent = [
        a
        for a in activities
        if a.type in _RUN_TYPES and window_start <= parse_iso_date(a.start_date_local) < today
    ]
    if not recent:
        return []
    longest_m = max((float(a.distance or 0) for a in recent), default=0.0)
    longest_s = max((float(a.moving_time or 0) for a in recent), default=0.0)
    horizon_end = today + timedelta(days=int(LONG_RUN_SPIKE["horizon_days"]))
    spikes: list[dict[str, Any]] = []
    for event in events:
        if event.category != "WORKOUT" or event.type not in _RUN_TYPES:
            continue
        day = parse_iso_date(event.start_date_local)
        if not today <= day < horizon_end:
            continue
        planned_m = float(event.distance or event.distance_target or 0)
        planned_s = float(event.moving_time or 0)
        if planned_m and longest_m:
            measure, planned, longest = "distance_m", planned_m, longest_m
        elif planned_s and longest_s:
            measure, planned, longest = "moving_time_s", planned_s, longest_s
        else:
            continue
        if planned > longest * LONG_RUN_SPIKE["max_ratio"]:
            spikes.append(
                {
                    "id": event.id,
                    "name": event.name,
                    "date": day.isoformat(),
                    "measure": measure,
                    "planned": round(planned),
                    "longest_last_30d": round(longest),
                    "ratio": round(planned / longest, 2),
                }
            )
    return spikes


def build_coach_brief(
    *,
    today: date,
    events: list[Event],
    activities: list[ActivitySummary],
    phase_context: dict[str, Any],
    current_fitness: dict[str, Any],
    tolerance: dict[str, Any],
    constraints: dict[str, Any],
    readiness_state: str | None,
    weather: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble the brief. Every input may be empty; omit what cannot be computed."""
    next_a, last_a = _a_race(events, today)
    phase = phase_context.get("current_phase")
    if phase in (None, "unspecified"):
        phase = "general_fitness"
    hours_block: dict[str, Any] = constraints.get("typical_weekly_hours") or {}
    hours: float | None = hours_block.get("median")
    ctl = current_fitness.get("ctl")
    tsb = current_fitness.get("tsb")

    brief: dict[str, Any] = {
        "today": _today_block(events, activities, today, readiness_state, tsb),
        "phase": {"name": phase, "source": phase_context.get("source", "unspecified")},
    }
    if next_a:
        brief["phase"]["a_race"] = next_a
    elif last_a:
        brief["phase"]["last_a_race"] = last_a
    focus = None if next_a else training_focus(events, today)
    if focus:
        brief["phase"]["focus"] = focus
    away = away_days(events, today)
    if away:
        brief["away"] = away
    unsynced = sync_errors(events, today)
    if unsynced:
        brief["sync_errors"] = unsynced
    brief["week_notes"] = week_notes(events, today)

    b_c_soon = [
        {
            "name": e.name,
            "category": e.category,
            "date": parse_iso_date(e.start_date_local).isoformat(),
            "days_out": (parse_iso_date(e.start_date_local) - today).days,
        }
        for e in events
        if e.category in ("RACE_B", "RACE_C")
        and 0
        <= (parse_iso_date(e.start_date_local) - today).days
        <= BRIEF_WINDOWS_DAYS["b_c_race_ahead"]
    ]
    if b_c_soon:
        brief["phase"]["b_c_races_within_14d"] = b_c_soon

    distribution = select_distribution(hours, phase)
    if distribution:
        brief["intensity_distribution"] = distribution

    weeks = completed_week_loads(activities, today)
    returning = recent_break(events, weeks, today)
    if returning is None or "this_week_load_pct" not in returning:
        returning = unlogged_break(activities, weeks, today) or returning
    if returning:
        brief["returning"] = returning
    loads = [float(w["load"]) for w in weeks]
    recent = loads[-3:]
    reference = round(sum(recent) / len(recent)) if recent else None
    since_recovery = weeks_since_recovery(loads) if loads else None
    recovery_due = (
        since_recovery is not None
        and since_recovery >= RAMP["consecutive_build_weeks_max"]
        and phase in ("base", "build", "general_fitness")
    )

    ramp = select_ramp_tier(tolerance, readiness_state) if tolerance else None
    load: dict[str, Any] = {}
    if weeks:
        load["last_completed_weeks"] = weeks[-4:]
        load["weeks_since_recovery_week"] = since_recovery
    target: int | None = None
    basis = ""
    days_out = next_a["days_out"] if next_a else None
    if returning and "this_week_load_pct" in returning:
        pct = returning["this_week_load_pct"]
        target = round(returning["pre_break_week_load"] * pct / 100)
        basis = (
            f"return from {returning['category'].lower()} ({returning['days_missed']} days "
            f"missed): rebuild week {returning['this_rebuild_week']} of "
            f"{returning['rebuild_weeks']}, {pct}% of the last full week before the break, "
            f"{returning['easy_days_first']} easy days first"
        )
    elif phase == "recovery" and reference is not None:
        target = round(reference * POST_A_RECOVERY_LOAD_PCT / 100)
        basis = (
            f"post-A recovery: at most {POST_A_RECOVERY_LOAD_PCT}% of recent weeks, no intensity"
        )
    elif phase == "taper" and reference is not None:
        key = "days_out_0_to_7" if (days_out is not None and days_out <= 7) else "days_out_8_to_14"
        pct = TAPER_WEEK_LOAD_PCT[key]
        target = round(reference * pct / 100)
        basis = f"taper: {pct}% of recent weeks (race day excluded), keep intensity, cut volume"
    elif recovery_due and reference is not None:
        pct = RAMP["recovery_week_load_pct"]
        target = round(reference * pct / 100)
        basis = f"recovery week due after {since_recovery} loading weeks: {pct}% of recent weeks"
    elif ctl is not None:
        if phase == "peak":
            rate = 0
            basis = "peak: hold CTL, race-specific intensity, no extra volume"
        elif ramp is not None:
            rate = ramp["ctl_per_week"]
            basis = f"{ramp['tier']} ramp, +{rate} CTL/week from CTL {ctl:g}"
        else:
            rate = RAMP["ctl_per_week"]["conservative"]
            basis = f"conservative ramp (no TSB history), +{rate} CTL/week from CTL {ctl:g}"
        target = round(7 * (float(ctl) + CTL_WEEK_GAIN_FACTOR * rate))
        cap_reference = max(loads[-1], float(reference)) if loads and reference else 0.0
        cap = round(cap_reference * RAMP_WEEK_OVER_WEEK_MAX)
        if cap_reference > 0 and target > cap:
            target = cap
            basis += (
                f"; capped at {RAMP_WEEK_OVER_WEEK_MAX:g}x the reference week "
                f"({cap_reference:g}) before the CTL rate applies"
            )
        elif cap_reference == 0:
            basis += (
                f"; no completed week with load in the window, so no {RAMP_WEEK_OVER_WEEK_MAX:g}x "
                "cap: confirm recent training before prescribing this"
            )
    if target is not None:
        load["next_week_target"] = {
            "load": target,
            "range": [
                round(target * WEEKLY_TARGET_BAND["range_low"]),
                round(target * WEEKLY_TARGET_BAND["range_high"]),
            ],
            "basis": basis,
        }
        load_block: dict[str, Any] = constraints.get("typical_weekly_load") or {}
        ceiling: float | None = load_block.get("p90")
        if ceiling and target > ceiling * WEEKLY_TARGET_BAND["p90_warning_ratio"]:
            load["next_week_target"]["warning"] = (
                f"above this athlete's p90 week ({ceiling:g}); confirm available hours first"
            )
    if ramp is not None:
        load["ramp"] = ramp
    load["recovery_week_due"] = bool(recovery_due)
    load["hard_sessions_per_week"] = _hard_sessions(phase, bool(recovery_due), hours)
    brief["load"] = load

    spikes = long_run_spikes(events, activities, today)
    if spikes:
        brief["long_run_spikes"] = spikes
    if weather is not None:
        brief["weather"] = weather

    brief["next_actions"] = _next_actions(
        brief=brief,
        phase=phase,
        recovery_due=bool(recovery_due),
    )
    follow_ups = _follow_ups(has_a_race=next_a is not None, focus=focus)
    if follow_ups:
        brief["follow_ups"] = follow_ups
    brief["provenance"] = _brief_provenance(
        brief=brief,
        phase_context=phase_context,
        current_fitness=current_fitness,
        tolerance=tolerance,
        constraints=constraints,
        readiness_state=readiness_state,
    )
    return brief


def _brief_provenance(
    *,
    brief: dict[str, Any],
    phase_context: dict[str, Any],
    current_fitness: dict[str, Any],
    tolerance: dict[str, Any],
    constraints: dict[str, Any],
    readiness_state: str | None,
) -> dict[str, Any]:
    """Trace each numeric brief subtree to Intervals fields or a versioned rule.

    A provenance path covers that value and all descendants. This keeps the
    brief readable while making every number reproducible without wrapping
    each scalar in a value/source envelope.
    """
    values: dict[str, dict[str, Any]] = {
        "today": {
            "kind": "computed",
            "rule_id": "today_action.v1",
            "inputs": [
                "events.start_date_local",
                "events.icu_intensity",
                "activities.start_date_local",
                "wellness.readiness_state",
                "wellness.tsb",
            ],
        },
        "phase": {
            "kind": "computed",
            "rule_id": "phase_context.v1",
            "inputs": [
                "events.category",
                "events.start_date_local",
                "events.end_date_local",
                "methodology.phase_from_a_race",
            ],
            "source": phase_context.get("source", "unspecified"),
        },
        "load": {
            "kind": "computed",
            "rule_id": "weekly_load_target.v1",
            "inputs": [
                "activities.icu_training_load",
                "activities.start_date_local",
                "wellness.ctl",
                "wellness.tsb_history",
                "methodology.ramp",
                "methodology.ramp_week_over_week_max",
                "methodology.taper",
            ],
        },
    }
    if "long_run_spikes" in brief:
        values["long_run_spikes"] = {
            "kind": "computed",
            "rule_id": "long_run_spike.v1",
            "inputs": [
                "events.distance",
                "events.moving_time",
                "activities.distance",
                "activities.moving_time",
                "methodology.long_run_spike",
            ],
        }
    if "weather" in brief:
        values["weather"] = {
            "kind": "computed",
            "rule_id": "weather_flags.v1",
            "inputs": [
                "weather_forecast.daily",
                "weather_forecast.hourly",
                "events.type",
                "events.indoor",
                "methodology.weather",
            ],
        }
    if "sync_errors" in brief:
        values["sync_errors"] = {
            "kind": "intervals_field",
            "inputs": ["events.push_errors", "events.start_date_local"],
        }
    if "away" in brief:
        values["away"] = {
            "kind": "intervals_field",
            "inputs": [
                "events.start_date_local",
                "events.end_date_local",
                "events.max_training_time",
            ],
        }
    if "returning" in brief:
        if brief["returning"].get("logged") is False:
            values["returning"] = {
                "kind": "computed",
                "rule_id": "return_from_unlogged_break.v1",
                "inputs": [
                    "activities.start_date_local",
                    "activities.icu_training_load",
                    "methodology.unlogged_break_zero_weeks_min",
                    "methodology.return_from_break",
                ],
            }
        else:
            values["returning"] = {
                "kind": "computed",
                "rule_id": "return_from_break.v1",
                "inputs": [
                    "events.start_date_local",
                    "events.end_date_local",
                    "activities.icu_training_load",
                    "methodology.return_from_break",
                ],
            }
    if "intensity_distribution" in brief:
        values["intensity_distribution"] = {
            "kind": "computed",
            "rule_id": "distribution_by_observed_hours.v1",
            "inputs": [
                "activities.moving_time",
                "methodology.distribution_models",
            ],
        }

    missing: list[str] = []
    if phase_context.get("source") in (None, "unspecified"):
        missing.append("calendar.RACE_A_or_PLAN")
    if current_fitness.get("ctl") is None:
        missing.append("wellness.ctl")
    if current_fitness.get("tsb") is None:
        missing.append("wellness.tsb")
    if not tolerance:
        missing.append("wellness.tsb_history")
    hours_block = constraints.get("typical_weekly_hours")
    if not isinstance(hours_block, dict) or cast(dict[str, Any], hours_block).get("median") is None:
        missing.append("activities.moving_time")
    load_block = brief.get("load")
    if not isinstance(load_block, dict) or not cast(dict[str, Any], load_block).get(
        "last_completed_weeks"
    ):
        missing.append("activities.icu_training_load")
    if readiness_state is None:
        missing.append("wellness.hrv_or_sleep_today")

    return {
        "engine_version": ENGINE_VERSION,
        "kb_version": KB_VERSION,
        "values": values,
        "missing_inputs": sorted(missing),
    }


def _next_actions(*, brief: dict[str, Any], phase: str, recovery_due: bool) -> list[str]:
    """Do-now list. Calendar work comes before profile questions (see `_follow_ups`)."""
    actions: list[str] = []
    today = brief["today"]
    if today["action"] == "ask_before_intensity":
        actions.append(
            "Ask how they slept and feel (or wait for the overnight sync); offer to log it "
            "with icu_update_wellness."
        )
    elif today["action"] in ("recovery_or_rest", "swap_hard_for_endurance"):
        actions.append(f"Tell them today's call first: {today['why']}.")
    unsynced: list[dict[str, Any]] = brief.get("sync_errors", [])
    if unsynced:
        actions.append(
            f"{len(unsynced)} planned session(s) did not reach the athlete's device "
            "(sync_errors): say which and the service's message before they set off. They "
            "fix the connection or send it again in Intervals.icu, or load it by hand; you "
            "cannot push it."
        )
    if not today["planned"] and not today.get("already_done"):
        actions.append(
            "Nothing planned today: propose one session that fits load.next_week_target "
            "and offer to add it to the Intervals calendar. That offer is this turn's question."
        )
    if phase == "recovery":
        actions.append(
            "Post-A recovery: 7-14 easy days, then review the race and set the next goal."
        )
    if phase == "taper":
        actions.append(
            "Taper: check the remaining days hold intensity and cut volume; no new stress."
        )
    returning = brief.get("returning")
    if returning and returning.get("logged") is False and returning["days_since_end"] == 1:
        actions.append(
            f"No load recorded for {returning['zero_load_weeks']} weeks and no SICK / INJURED "
            "event: ask what happened before planning. Illness or injury adds the safety "
            "screen and limits in playbook section 7."
        )
    if returning and returning.get("in_rebuild"):
        actions.append(
            f"Back from {returning['category'].lower()} ({returning['end']}): check the return "
            "week is on the calendar before planning anything harder; offer to write it if not."
        )
    weather: dict[str, Any] = brief.get("weather") or {}
    movable = [
        s for s in weather.get("flagged_sessions", []) if s.get("act") == "offer_move_or_indoor"
    ]
    if movable:
        city = weather["city"]
        ask_city = (
            f" Several forecast locations are on ({city} used): ask where they will be first."
            if weather.get("other_enabled_locations")
            else ""
        )
        actions.append(
            f"Weather in {city} flags {len(movable)} planned outdoor session(s) "
            "(weather.flagged_sessions): name the city, then offer a move to a clear day "
            "this week or the indoor version; write on yes." + ask_city
        )
    if recovery_due:
        actions.append(
            "Propose next week as a recovery week now (day-by-day table inside "
            "load.next_week_target) and offer to add it to the calendar."
        )
    actions.append(
        "Before writing events call icu_get_coaching_guide. On a yes, write in the same "
        "turn, confirm what is now on the calendar, then ask the first of follow_ups."
    )
    return actions


def _follow_ups(*, has_a_race: bool, focus: dict[str, Any] | None) -> list[str]:
    """Questions to ask after the calendar offer is answered, one per turn."""
    items: list[str] = []
    if not has_a_race and not focus:
        items.append(
            "No future RACE_A and no Focus note: ask what they are training for (a "
            "placeholder date is fine). If there is no race, offer a NOTE named 'Focus: "
            "<their answer>' from today to a review date 8-12 weeks out so this question "
            "is not asked again. Until then coach general fitness; do not invent a season plan."
        )
    return items
