"""Composite athlete-state read for coaching — one grounding call."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from typing import Annotated, Any, TypeVar, cast
from zoneinfo import ZoneInfo

from fastmcp import Context

from ..auth import ICUConfig
from ..client import ICUAPIError, ICUClient
from ..identity import credential_key
from ..models import ActivityStream, ActivitySummary, CurveSet, Event, SportSettings, Wellness
from ..response_builder import ResponseBuilder
from .athlete_state_compute import (
    calendar_block,
    compliance_block,
    ctl_trend,
    current_fitness,
    derive_phase_context,
    derived_flags,
    durability_from_streams,
    empty_subjective_days,
    fitness_points,
    ftp_check,
    ftp_from_settings,
    gaps,
    latest_ride_eftp,
    observed_constraints,
    power_keys,
    readiness_block,
    sport_constraints,
    trailing_weekly_ramps,
    tsb_tolerance,
    weekly_fitness_series,
)
from .coach_brief import MAX_TODAY_FLAGS, build_coach_brief, today_flags, training_focus
from .data_quality import data_quality_report, is_strava_stub, stream_sensor_issues
from .onboarding import onboarding_block
from .weather import fetch_forecast, weather_block

VALID_INCLUDE = frozenset(
    {
        "fitness_form",
        "power_profile",
        "calendar",
        "phase_context",
        "athlete_constraints",
        "compliance",
        "readiness",
        "durability",
    }
)
DEFAULT_INCLUDE = frozenset(VALID_INCLUDE - {"durability"})
MAX_LOOKBACK_DAYS = 365
MAX_HORIZON_DAYS = 365
ACTIVITY_LIMIT = 200
# The activity fetch asks for this many per lookback day (floor ACTIVITY_LIMIT), so a
# year's lookback is not cut to its newest 200 activities.
ACTIVITIES_PER_LOOKBACK_DAY = 3
DURABILITY_ACTIVITY_CAP = 6
QUALITY_STREAM_ACTIVITY_CAP = 12
MIN_DURABILITY_MOVING_S = 3600
_RIDE_TYPES = frozenset({"Ride", "VirtualRide"})

SERIES_WEEKS = 12

# (credential, athlete id) → IANA timezone from the Intervals profile. The server
# clock is often UTC (Docker), which makes "today" tomorrow every evening.
_timezone_cache: dict[tuple[str, str], str] = {}


async def _athlete_today(client: ICUClient, athlete_id: str) -> tuple[date, str | None]:
    """Today in the athlete's own timezone; server date if the profile is unreachable."""
    cache_key = (credential_key(client.config), athlete_id)
    tz_name = _timezone_cache.get(cache_key)
    if tz_name is None:
        try:
            response = await client._request("GET", f"/athlete/{athlete_id}")  # pyright: ignore[reportPrivateUsage]
            raw = response.json().get("timezone")
            if isinstance(raw, str) and raw:
                ZoneInfo(raw)
                tz_name = raw
                _timezone_cache[cache_key] = raw
        except Exception:
            tz_name = None
    if tz_name is None:
        return date.today(), None
    return datetime.now(ZoneInfo(tz_name)).date(), tz_name


# (credential, athlete id, ISO week) → durability payload. The credential is part
# of the key so one caller cannot read another's cached block by passing their id.
_durability_cache: dict[tuple[str, str, str], dict[str, Any]] = {}


def _parse_include(include: list[str] | str | None) -> set[str] | str:
    """Return a set of blocks, or an error message."""
    if include is None:
        return set(DEFAULT_INCLUDE)
    raw: list[str]
    if isinstance(include, str):
        raw = [part.strip() for part in include.split(",") if part.strip()]
    else:
        raw = [part.strip() for part in include if part and part.strip()]
    if not raw:
        return set(DEFAULT_INCLUDE)
    unknown = [name for name in raw if name not in VALID_INCLUDE]
    if unknown:
        valid = ", ".join(sorted(VALID_INCLUDE))
        return f"Unknown include block(s): {', '.join(unknown)}. Valid: {valid}"
    return set(raw)


async def get_athlete_state(
    athlete_id: Annotated[
        str | None, "Athlete ID (only for coaches; uses configured default otherwise)"
    ] = None,
    horizon_days: Annotated[
        int,
        "Forward calendar window in days (default 90). Pass 365 for a season / year-out plan.",
    ] = 90,
    lookback_days: Annotated[
        int, "History window in days for trends, TSB tolerance, and observed load (default 180)"
    ] = 180,
    include: Annotated[
        list[str] | str | None,
        "Blocks to return in data. Default: all except durability. "
        "analysis (coach_brief, gaps, flags) is the same whatever this says. "
        "fitness_form, power_profile, calendar, phase_context, athlete_constraints, "
        "compliance, readiness, durability.",
    ] = None,
    ctx: Context | None = None,
) -> str:
    """START HERE for any training conversation (icu_get_athlete_state / athlete state).

    One call returns who this athlete is right now: today's date and weekday in
    their timezone, fitness trajectory, empirical TSB tolerance, races, observed
    load, readiness, gaps, plus `analysis.coach_brief` — the server-computed
    prescription (phase, intensity distribution, ramp tier, next week's load
    target, today's go / swap / rest call, ordered next actions). Call it first
    for "what should I do today", "how am I doing", planning a week or season,
    or before any calendar write; then icu_get_coaching_guide once. Use the
    brief's numbers as given. Not today's snapshot (icu_get_fitness_summary) and
    not the raw PMC series (icu_get_fitness_chart). Season / year-out:
    horizon_days=365. Durability kJ bins are opt-in via include=durability.
    """
    assert ctx is not None
    config: ICUConfig = await ctx.get_state("config")

    if lookback_days < 0 or horizon_days < 0:
        return ResponseBuilder.build_error_response(
            "lookback_days and horizon_days must be zero or positive.",
            error_type="validation_error",
        )
    if lookback_days > MAX_LOOKBACK_DAYS:
        return ResponseBuilder.build_error_response(
            f"lookback_days cannot exceed {MAX_LOOKBACK_DAYS}.",
            error_type="validation_error",
        )
    if horizon_days > MAX_HORIZON_DAYS:
        return ResponseBuilder.build_error_response(
            f"horizon_days cannot exceed {MAX_HORIZON_DAYS}.",
            error_type="validation_error",
        )

    parsed = _parse_include(include)
    if isinstance(parsed, str):
        return ResponseBuilder.build_error_response(parsed, error_type="validation_error")
    blocks = parsed

    resolved_athlete = athlete_id or config.intervals_icu_athlete_id

    # `include` trims the returned `data` only. The analysis (coach brief, gaps,
    # flags, ftp_check, data-quality checks) reads every source, so every call
    # fetches them all; a narrower include must not yield a brief built on
    # missing inputs. Durability's extra stream reads stay opt-in.

    try:
        async with ICUClient(config) as client:
            today, tz_name = await _athlete_today(client, resolved_athlete)
            oldest = (today - timedelta(days=lookback_days)).isoformat()
            newest = (today + timedelta(days=horizon_days)).isoformat()
            activity_limit = max(ACTIVITY_LIMIT, lookback_days * ACTIVITIES_PER_LOOKBACK_DAY)

            async def _wellness() -> list[Wellness]:
                return await client.get_wellness(
                    athlete_id=athlete_id, oldest=oldest, newest=today.isoformat()
                )

            async def _events() -> list[Event]:
                return await client.get_events(athlete_id=athlete_id, oldest=oldest, newest=newest)

            async def _activities() -> list[ActivitySummary]:
                return await client.get_activities(
                    athlete_id=athlete_id,
                    oldest=oldest,
                    newest=today.isoformat(),
                    limit=activity_limit,
                )

            async def _curves() -> CurveSet | None:
                return await client.get_power_curves(
                    athlete_id=athlete_id, type="Ride", curves="42d,90d,365d"
                )

            async def _settings() -> list[SportSettings]:
                return await client.get_sport_settings(athlete_id=athlete_id)

            async def _forecast() -> dict[str, Any]:
                return await fetch_forecast(client, resolved_athlete)

            gathered = await asyncio.gather(
                _wellness(),
                _events(),
                _activities(),
                _curves(),
                _settings(),
                _forecast(),
                return_exceptions=True,
            )

            (
                wellness_res,
                events_res,
                activities_res,
                curves_res,
                settings_res,
                forecast_res,
            ) = gathered
            fetch_errors: list[str] = []

            wellness = _unwrap(wellness_res, "wellness", fetch_errors, default=list[Wellness]())
            events = _unwrap(events_res, "events", fetch_errors, default=list[Event]())
            activities = _unwrap(
                activities_res, "activities", fetch_errors, default=list[ActivitySummary]()
            )
            curve_set = _unwrap(curves_res, "power_curves", fetch_errors, default=None)
            settings = _unwrap(
                settings_res, "sport_settings", fetch_errors, default=list[SportSettings]()
            )
            stream_issues = await _quality_stream_issues(client, activities, settings)
            # A full page means older activities were cut off, possibly part of the
            # oldest day returned, so the covered window starts the day after it.
            activities_from = (
                min(a.start_date_local.date() for a in activities) + timedelta(days=1)
                if activities and len(activities) >= activity_limit
                else None
            )
            quality = data_quality_report(
                activities=activities,
                wellness=wellness,
                settings=settings,
                stream_issues=stream_issues,
                today=today,
                activities_from=activities_from,
            )
            excluded_activity_ids = set(quality["excluded_activity_ids"])
            model_activities = [
                activity for activity in activities if activity.id not in excluded_activity_ids
            ]

            data: dict[str, Any] = {
                "athlete_id": resolved_athlete,
                "date": today.isoformat(),
                "weekday": today.strftime("%A"),
                "timezone": tz_name or "server_clock",
                "lookback_days": lookback_days,
                "horizon_days": horizon_days,
            }
            analysis: dict[str, Any] = {}

            daily = fitness_points(wellness, today) if wellness else []
            weekly = weekly_fitness_series(daily)

            if "fitness_form" in blocks:
                current = current_fitness(daily, today)
                form: dict[str, Any] = {}
                if current:
                    form["current"] = current
                if weekly:
                    form["series"] = weekly[-SERIES_WEEKS:]
                ramps = trailing_weekly_ramps(weekly)
                if current.get("ramp_rate") is not None or ramps:
                    ramp_block: dict[str, Any] = {}
                    if current.get("ramp_rate") is not None:
                        ramp_block["current_weekly"] = current["ramp_rate"]
                    if ramps:
                        ramp_block["trailing_4wk"] = ramps
                    form["ramp_rate"] = ramp_block
                trend = ctl_trend(daily, today)
                if trend:
                    form["ctl_trend"] = trend
                tolerance = tsb_tolerance(daily)
                if tolerance:
                    form["tsb_tolerance"] = tolerance
                data["fitness_form"] = form

            ftp_info = ftp_from_settings(settings) if settings else {}
            power: dict[str, dict[str, int]] = {}
            if curve_set and curve_set.curves:
                power = power_keys(curve_set.curves)
            if "power_profile" in blocks:
                profile: dict[str, Any] = {}
                if power:
                    profile["curves"] = power
                profile.update(ftp_info)
                data["power_profile"] = profile
            check = ftp_check(
                ftp=ftp_info.get("estimated_ftp"),
                power=power,
                eftp=latest_ride_eftp(wellness) if wellness else None,
            )
            if check:
                analysis["ftp_check"] = check

            cal = calendar_block(events, today, horizon_days)
            races: list[dict[str, Any]] = cal.get("goal_events") or []
            phase = derive_phase_context(events, today)
            if "calendar" in blocks:
                data["calendar"] = cal
            if "phase_context" in blocks:
                data["phase_context"] = phase
                if "calendar" in data:
                    data["calendar"]["phase_context"] = phase

            constraints = observed_constraints(
                model_activities,
                lookback_days,
                today=today,
                activities_from=activities_from,
            )
            constraints.update(sport_constraints(settings))
            if "athlete_constraints" in blocks:
                data["athlete_constraints"] = constraints

            compliance = compliance_block(events, model_activities, today, lookback_days)
            if "compliance" in blocks:
                data["compliance"] = compliance

            readiness = readiness_block(wellness, today)
            if "readiness" in blocks:
                data["readiness"] = readiness

            if "durability" in blocks:
                durability = await _durability_block(
                    client, resolved_athlete, model_activities, today
                )
                if durability:
                    if "power_profile" not in data:
                        data["power_profile"] = {}
                    data["power_profile"]["durability"] = durability

            analysis["coach_brief"] = build_coach_brief(
                today=today,
                events=events,
                activities=model_activities,
                phase_context=phase,
                current_fitness=current_fitness(daily, today) if daily else {},
                tolerance=tsb_tolerance(daily) if daily else {},
                constraints=constraints,
                readiness_state=readiness.get("readiness_state"),
                weather=weather_block(forecast_res, events, today),
            )

            flags = derived_flags(
                ftp=ftp_info.get("estimated_ftp"),
                power=power,
                constraints=constraints,
                compliance=compliance,
            )
            if flags:
                analysis["derived_flags"] = flags

            analysis["gaps"] = (
                gaps(
                    horizon_days=horizon_days,
                    races=races,
                    phase_source=phase.get("source"),
                    subjective_empty_days=empty_subjective_days(wellness, today),
                    has_power=bool(power),
                    readiness_state=readiness.get("readiness_state"),
                    has_focus=bool(events and training_focus(events, today)),
                )
                + quality["gaps"]
            )
            provenance = analysis["coach_brief"]["provenance"]
            provenance["data_quality"] = {
                "rule_id": "activity_data_quality.v1",
                "activities_checked": quality["activities_checked"],
                "stream_activities_checked": quality["stream_activities_checked"],
                "excluded_activity_ids": quality["excluded_activity_ids"],
                "exclusion_policy": (
                    "Activities named by data-quality gaps are excluded from coach models."
                ),
            }
            analysis["coach_brief"].update(
                today_flags(
                    brief=analysis["coach_brief"],
                    ftp_check=analysis.get("ftp_check"),
                    gaps=analysis["gaps"],
                )
            )
            # A failed read looks like an empty one: without the calendar, every
            # athlete looks new, and without the rest the audit reports no data.
            failed_sources = {error.split(":", 1)[0] for error in fetch_errors}
            if not failed_sources & _ONBOARDING_SOURCES:
                onboarding = onboarding_block(
                    events=events,
                    activities=activities,
                    wellness=wellness,
                    settings=settings,
                    today=today,
                    lookback_days=lookback_days,
                    has_goal=bool({"a_race", "focus"} & set(analysis["coach_brief"]["phase"])),
                    weekly_hours=constraints.get("typical_weekly_hours"),
                    privacy_url=config.intervals_icu_privacy_url.strip() or None,
                )
                if onboarding:
                    mark_onboarding(analysis["coach_brief"], onboarding)
            if fetch_errors:
                mark_partial(analysis["coach_brief"], fetch_errors)

            metadata: dict[str, Any] = {
                "include": sorted(blocks),
                "usage": (
                    "Lead with analysis.coach_brief: use its numbers as given. Call "
                    "icu_get_coaching_guide once per conversation before advising or "
                    "writing events. Offer to add proposed sessions to the calendar; on yes, write "
                    "in the same turn, then ask coach_brief.follow_ups. Quote analysis.ftp_check "
                    "for FTP."
                ),
            }
            if fetch_errors:
                metadata["partial_errors"] = fetch_errors

            return ResponseBuilder.build_response(
                data,
                analysis=analysis,
                metadata=metadata,
                query_type="athlete_state",
            )

    except ICUAPIError as e:
        return ResponseBuilder.build_error_response(e.message, error_type="api_error")
    except Exception as e:
        return ResponseBuilder.build_error_response(
            f"Unexpected error: {str(e)}", error_type="internal_error"
        )


T = TypeVar("T")


# What the brief loses when one source fails, in the athlete's terms.
_PARTIAL_EFFECTS: dict[str, str] = {
    "events": "the calendar: today's plan, races, away days and illness windows",
    "activities": "completed sessions: weekly load, the next-week target and compliance",
    "wellness": "fitness, form and readiness (CTL, TSB, HRV, sleep)",
    "power_curves": "best efforts and the FTP check",
    "sport_settings": "thresholds and zones",
}


def mark_partial(brief: dict[str, Any], fetch_errors: list[str]) -> None:
    """Name the sources Intervals did not return, and stop the brief reading as whole.

    A failed read leaves its input empty, so without this the brief would say
    "nothing planned today" when the calendar simply did not load.
    """
    failed = [error.split(":", 1)[0] for error in fetch_errors]
    brief["partial"] = {
        "failed_sources": failed,
        "affects": {name: _PARTIAL_EFFECTS.get(name, name) for name in failed},
        "errors": fetch_errors,
    }
    actions: list[str] = brief.get("next_actions", [])
    if "events" in failed:
        actions = [a for a in actions if not a.startswith("Nothing planned today")]
    lead = (
        f"Intervals.icu did not return {', '.join(failed)} on this call, so the brief is "
        "partial (partial.affects). Say so in one line, do not fill the gap from memory, "
        "and call icu_get_athlete_state again in a minute before planning or writing events."
    )
    brief["next_actions"] = [lead, *actions]
    flags: list[str] = [f"Partial brief: no {', '.join(failed)} from Intervals.icu."]
    flags += brief.get("flags", [])
    flags += brief.get("flags_more", [])
    brief["flags"] = flags[:MAX_TODAY_FLAGS]
    if flags[MAX_TODAY_FLAGS:]:
        brief["flags_more"] = flags[MAX_TODAY_FLAGS:]
    brief["provenance"]["missing_inputs"] = sorted(
        {*brief["provenance"].get("missing_inputs", []), *(f"fetch.{name}" for name in failed)}
    )


# The reads onboarding judges the athlete by.
_ONBOARDING_SOURCES = {"events", "activities", "wellness", "sport_settings"}


def mark_onboarding(brief: dict[str, Any], onboarding: dict[str, Any]) -> None:
    """Put the Get started routine ahead of everything else for a new athlete."""
    brief["onboarding"] = onboarding
    brief["next_actions"] = [
        "New to this coach (coach_brief.onboarding): run the Get started routine first. "
        "Consent points once, the data audit in a few lines, then onboarding.questions "
        "one per turn, then propose a first week and write it on a yes.",
        *brief.get("next_actions", []),
    ]
    # The goal question replaces the A-race follow-up.
    brief.pop("follow_ups", None)
    brief["provenance"]["values"]["onboarding"] = {
        "kind": "computed",
        "rule_id": "onboarding_audit.v1",
        "inputs": [
            "events.external_id",
            "events.tags",
            "activities.type",
            "activities.icu_average_watts",
            "activities.average_heartrate",
            "activities.source",
            "wellness.hrv",
            "wellness.sleepSecs",
            "sport_settings.thresholds",
        ],
    }


def _unwrap(
    value: T | BaseException,
    label: str,
    errors: list[str],
    default: T,
) -> T:
    if isinstance(value, BaseException):
        errors.append(f"{label}: {value}")
        return default
    return value


async def _quality_stream_issues(
    client: ICUClient,
    activities: list[ActivitySummary],
    settings: list[SportSettings],
) -> dict[str, list[str]]:
    """Check recent sensor-bearing activities without making state unbounded."""
    candidates = [
        activity
        for activity in activities
        if not is_strava_stub(activity)
        and (activity.moving_time or 0) >= 600
        and (activity.average_watts is not None or activity.average_heartrate is not None)
    ]
    candidates.sort(key=lambda activity: activity.start_date_local, reverse=True)
    chosen = candidates[:QUALITY_STREAM_ACTIVITY_CAP]
    if not chosen:
        return {}

    async def _streams(activity: ActivitySummary) -> list[ActivityStream]:
        names: list[str] = ["cadence"]
        if activity.average_watts is not None:
            names.append("watts")
        if activity.average_heartrate is not None:
            names.append("heartrate")
        return await client.get_activity_streams(activity.id, names)

    traces = await asyncio.gather(
        *[_streams(activity) for activity in chosen], return_exceptions=True
    )
    settings_by_type = {setting.type: setting for setting in settings if setting.type}
    issues: dict[str, list[str]] = {}
    for activity, trace in zip(chosen, traces, strict=True):
        if isinstance(trace, BaseException):
            continue
        setting_type = "Ride" if activity.type in _RIDE_TYPES else activity.type
        setting = settings_by_type.get(setting_type) if setting_type else None
        found = stream_sensor_issues(
            trace,
            ftp=setting.ftp if setting else None,
            max_hr=setting.max_hr if setting else None,
        )
        issues[activity.id] = found
    return issues


async def _durability_block(
    client: ICUClient,
    athlete_id: str,
    activities: list[ActivitySummary],
    today: date,
) -> dict[str, Any] | None:
    iso = today.isocalendar()
    cache_key = (credential_key(client.config), athlete_id, f"{iso.year}-W{iso.week:02d}")
    cached = _durability_cache.get(cache_key)
    if cached is not None:
        return cached

    candidates = [
        a
        for a in activities
        if a.type in _RIDE_TYPES and (a.moving_time or 0) >= MIN_DURABILITY_MOVING_S
    ]
    candidates.sort(key=lambda a: a.moving_time or 0, reverse=True)
    chosen = candidates[:DURABILITY_ACTIVITY_CAP]
    if not chosen:
        return None

    async def _watts(activity_id: str) -> list[float]:
        streams = await client.get_activity_streams(activity_id, ["watts"])
        for stream in streams:
            name = stream.type or stream.name
            raw: Any = stream.data
            if name == "watts" and isinstance(raw, list):
                items = cast(list[Any], raw)
                return [float(x) if isinstance(x, int | float) else 0.0 for x in items]
        return []

    traces = await asyncio.gather(
        *[_watts(a.id) for a in chosen],
        return_exceptions=True,
    )
    samples: list[list[float]] = []
    for trace in traces:
        if isinstance(trace, list) and trace:
            samples.append(trace)
    if not samples:
        return None
    payload = durability_from_streams(samples)
    _durability_cache[cache_key] = payload
    return payload
