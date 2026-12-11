"""Coach brief: deterministic prescription from methodology tables."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from intervals_icu_mcp.coaching.athlete_state_compute import (
    _intensity_bin,
    derive_phase_context,
    derived_flags,
    ftp_check,
    gaps,
)
from intervals_icu_mcp.coaching.coach_brief import (
    away_days,
    build_coach_brief,
    completed_week_loads,
    intensity_factor,
    select_distribution,
    select_ramp_tier,
    sync_errors,
    today_flags,
    training_focus,
    week_notes,
    weeks_since_recovery,
)
from intervals_icu_mcp.models import ActivitySummary, Event
from intervals_icu_mcp.tools.coaching_guide import get_coaching_guide

TODAY = date(2026, 11, 16)  # a Monday


def _activity(day: date, load: int, intensity: float | None = None) -> ActivitySummary:
    return ActivitySummary.model_validate(
        {
            "id": f"i{day.toordinal()}{load}",
            "start_date_local": datetime(day.year, day.month, day.day, 9).isoformat(),
            "type": "Ride",
            "name": "Ride",
            "moving_time": 3600,
            "icu_training_load": load,
            "icu_intensity": intensity,
        }
    )


def _event(day: date, category: str, **extra) -> Event:
    return Event.model_validate(
        {
            "id": day.toordinal(),
            "start_date_local": day.isoformat(),
            "name": "E",
            "category": category,
            **extra,
        }
    )


def _weeks(loads: list[int]) -> list[ActivitySummary]:
    """One activity per completed week, oldest first, ending the week before TODAY."""
    start = TODAY - timedelta(days=7 * len(loads))
    return [_activity(start + timedelta(days=7 * i + 2), load) for i, load in enumerate(loads)]


def _brief(**overrides):
    args = {
        "today": TODAY,
        "events": [],
        "activities": _weeks([500, 520, 540, 560]),
        "phase_context": {"current_phase": None, "source": "unspecified"},
        "current_fitness": {"ctl": 70.0, "tsb": -5.0},
        "tolerance": {
            "min_observed": -38.0,
            "excursions_below_-25": 8,
            "median_days_to_recover": 5.0,
        },
        "constraints": {
            "typical_weekly_hours": {"median": 10.5},
            "typical_weekly_load": {"p90": 840.0},
        },
        "readiness_state": "green",
    }
    args.update(overrides)
    return build_coach_brief(**args)


class TestProvenance:
    def test_versions_and_sources_are_deterministic(self):
        first = _brief()
        second = _brief()

        assert first == second
        provenance = first["provenance"]
        assert provenance["engine_version"] == "1.3.0"
        assert provenance["kb_version"] == "1.7.0"
        assert provenance["values"]["load"]["rule_id"] == "weekly_load_target.v1"
        assert provenance["values"]["phase"]["source"] == "unspecified"

    def test_missing_inputs_are_named(self):
        brief = _brief(
            activities=[],
            phase_context={},
            current_fitness={},
            tolerance={},
            constraints={},
            readiness_state=None,
        )

        assert brief["provenance"]["missing_inputs"] == [
            "activities.icu_training_load",
            "activities.moving_time",
            "calendar.RACE_A_or_PLAN",
            "wellness.ctl",
            "wellness.hrv_or_sleep_today",
            "wellness.tsb",
            "wellness.tsb_history",
        ]


class TestIntensityScale:
    def test_percent_is_normalized(self):
        assert intensity_factor(81.0) == 0.81
        assert intensity_factor(0.81) == 0.81
        assert intensity_factor(None) is None

    def test_bins_accept_percent(self):
        assert _intensity_bin(66.3) == "recovery"
        assert _intensity_bin(81.0) == "endurance"
        assert _intensity_bin(0.9) == "threshold"
        assert _intensity_bin(101.0) == "vo2"


class TestWeeks:
    def test_current_week_excluded_and_gaps_zero_filled(self):
        activities = [
            _activity(date(2026, 10, 27), 300),
            _activity(date(2026, 11, 10), 400),
            _activity(TODAY, 999),
        ]
        weeks = completed_week_loads(activities, TODAY)
        assert [w["load"] for w in weeks] == [300, 0, 400]
        assert weeks[-1]["week_start"] == "2026-11-09"

    def test_weeks_since_recovery(self):
        assert weeks_since_recovery([500, 520, 300, 520, 540]) == 2
        assert weeks_since_recovery([500, 520, 540, 300]) == 0
        assert weeks_since_recovery([500, 520, 540, 560]) == 4


class TestRampTier:
    def test_aggressive_when_deep_and_fast_recovery(self):
        tier = select_ramp_tier(
            {"min_observed": -38, "excursions_below_-25": 8, "median_days_to_recover": 5.0}, "green"
        )
        assert tier["tier"] == "aggressive" and tier["ctl_per_week"] == 7

    def test_red_readiness_drops_a_tier(self):
        tier = select_ramp_tier(
            {"min_observed": -38, "excursions_below_-25": 8, "median_days_to_recover": 5.0}, "red"
        )
        assert tier["tier"] == "standard"

    def test_slow_recovery_is_conservative(self):
        tier = select_ramp_tier(
            {"min_observed": -30, "excursions_below_-25": 3, "median_days_to_recover": 16.0}, None
        )
        assert tier["tier"] == "conservative"

    def test_no_deep_history(self):
        assert select_ramp_tier({"min_observed": -8.0}, None)["tier"] == "conservative"
        assert select_ramp_tier({"min_observed": -18.0}, None)["tier"] == "standard"


class TestDistribution:
    def test_by_hours(self):
        assert select_distribution(4.0, "build")["model"] == "threshold"
        assert select_distribution(5.9, "build")["model"] == "threshold"
        assert select_distribution(6.0, "build")["model"] == "pyramidal"
        assert select_distribution(7.9, "build")["model"] == "pyramidal"
        assert select_distribution(8.0, "build")["model"] == "polarized"
        assert select_distribution(16.0, "build")["model"] == "polarized"
        assert select_distribution(None, "base") == {}

    def test_polarized_offers_pyramidal_for_recreational_athletes(self):
        assert "alternative" in select_distribution(10.5, "base")
        assert "alternative" not in select_distribution(7.0, "base")

    def test_shares_are_the_trial_arms(self):
        shares = select_distribution(7.0, "build")["time_share"]
        assert shares == {"z1_easy": 0.80, "z2_tempo_threshold": 0.12, "z3_vo2_plus": 0.08}

    def test_methodology_text_matches_the_cut_offs(self):
        from intervals_icu_mcp.coaching.methodology import METHODOLOGY_SPEC

        assert "8h and over:        polarized" in METHODOLOGY_SPEC
        assert "6h to under 8h:     pyramidal" in METHODOLOGY_SPEC
        assert "under 6h:           threshold" in METHODOLOGY_SPEC
        assert "Polarized: z1 0.75 / z2 0.08 / z3 0.17." in METHODOLOGY_SPEC


class TestBrief:
    def test_general_fitness_without_a_race(self):
        brief = _brief()
        assert brief["phase"]["name"] == "general_fitness"
        assert brief["today"]["weekday"] == "Mon"
        assert brief["today"]["next_monday"] == "2026-11-23"
        # the race question waits until the calendar offer is answered
        assert not any("RACE_A" in a for a in brief["next_actions"])
        assert any("RACE_A" in f for f in brief["follow_ups"])
        # four loading weeks in a row → recovery week at 60% of the last three
        assert brief["load"]["recovery_week_due"] is True
        assert brief["load"]["next_week_target"]["load"] == round(540 * 0.6)
        assert brief["load"]["hard_sessions_per_week"] == 1

    def test_build_target_from_ctl_and_ramp(self):
        race = _event(TODAY + timedelta(days=60), "RACE_A", type="Ride")
        brief = _brief(
            events=[race],
            activities=_weeks([500, 520, 300, 520]),
            phase_context={"current_phase": "build", "source": "derived_from_race"},
        )
        assert brief["phase"]["a_race"]["days_out"] == 60
        assert brief["load"]["recovery_week_due"] is False
        # 7 x (70 + 6.51 x 7) = 809 is above 1.3 x the 520 reference week
        assert brief["load"]["next_week_target"]["load"] == round(520 * 1.3)
        assert "capped at 1.3x" in brief["load"]["next_week_target"]["basis"]
        assert "follow_ups" not in brief

    def test_build_target_from_ctl_and_ramp_when_cap_does_not_bind(self):
        race = _event(TODAY + timedelta(days=60), "RACE_A", type="Ride")
        brief = _brief(
            events=[race],
            activities=_weeks([700, 720, 430, 720]),
            phase_context={"current_phase": "build", "source": "derived_from_race"},
        )
        target = brief["load"]["next_week_target"]
        assert target["load"] == round(7 * (70 + 6.51 * 7))
        assert "capped" not in target["basis"]


class TestWeekOverWeekCap:
    """From a steady week (7 x CTL), the conservative tier (r = 3) is capped at 1.3x."""

    @staticmethod
    def _steady(ctl: float) -> dict:
        week = round(7 * ctl)
        return _brief(
            activities=_weeks([week, week, round(week * 0.6), week]),
            phase_context={"current_phase": "build", "source": "derived_from_race"},
            events=[_event(TODAY + timedelta(days=60), "RACE_A", type="Ride")],
            current_fitness={"ctl": ctl, "tsb": -5.0},
            tolerance={"min_observed": -8.0},
            constraints={"typical_weekly_hours": {"median": 8.0}},
        )

    def test_cap_binds_at_low_ctl(self):
        for ctl in (15.0, 30.0, 50.0):
            target = self._steady(ctl)["load"]["next_week_target"]
            assert target["load"] == round(round(7 * ctl) * 1.3), ctl

    def test_tier_binds_at_high_ctl(self):
        target = self._steady(80.0)["load"]["next_week_target"]
        assert target["load"] == round(7 * (80 + 6.51 * 3))

    def test_recovery_week_does_not_lower_the_next_week(self):
        # last week was a 60% recovery week; the 3-week mean (467) is the reference
        brief = _brief(
            activities=_weeks([560, 560, 560, 280]),
            phase_context={"current_phase": "build", "source": "derived_from_race"},
            events=[_event(TODAY + timedelta(days=60), "RACE_A", type="Ride")],
            current_fitness={"ctl": 80.0, "tsb": 5.0},
            tolerance={"min_observed": -8.0},
        )
        assert brief["load"]["next_week_target"]["load"] == round(467 * 1.3)


def _run(day: date, metres: float, seconds: int) -> ActivitySummary:
    return ActivitySummary.model_validate(
        {
            "id": f"r{day.toordinal()}",
            "start_date_local": datetime(day.year, day.month, day.day, 7).isoformat(),
            "type": "Run",
            "name": "Run",
            "distance": metres,
            "moving_time": seconds,
            "icu_training_load": 50,
        }
    )


class TestLongRunSpike:
    def test_flags_a_planned_run_over_110_percent_of_the_30_day_longest(self):
        runs = [_run(TODAY - timedelta(days=d), 10000, 3000) for d in (3, 10, 40)]
        runs.append(_run(TODAY - timedelta(days=40), 20000, 6000))  # outside the window
        planned = _event(
            TODAY + timedelta(days=5), "WORKOUT", type="Run", name="Long run", distance=11500
        )
        ok = _event(TODAY + timedelta(days=6), "WORKOUT", type="Run", name="Easy", distance=10900)
        brief = _brief(activities=_weeks([500, 520, 300, 520]) + runs, events=[planned, ok])
        spikes = brief["long_run_spikes"]
        assert [s["name"] for s in spikes] == ["Long run"]
        assert spikes[0]["ratio"] == 1.15
        assert spikes[0]["longest_last_30d"] == 10000
        assert brief["provenance"]["values"]["long_run_spikes"]["rule_id"] == "long_run_spike.v1"
        flags = today_flags(brief=brief, ftp_check=None, gaps=None)
        assert any("Long run" in f for f in flags["flags"])

    def test_falls_back_to_moving_time(self):
        runs = [_run(TODAY - timedelta(days=4), 0, 3600)]
        planned = _event(TODAY + timedelta(days=2), "WORKOUT", type="Run", moving_time=4500)
        brief = _brief(activities=runs, events=[planned])
        assert brief["long_run_spikes"][0]["measure"] == "moving_time_s"

    def test_rides_and_athletes_without_recent_runs_are_not_checked(self):
        ride = _event(TODAY + timedelta(days=2), "WORKOUT", type="Ride", moving_time=20000)
        run = _event(TODAY + timedelta(days=2), "WORKOUT", type="Run", distance=30000)
        brief = _brief(events=[ride, run])
        assert "long_run_spikes" not in brief

    def test_empty_day_offers_calendar_write_before_follow_ups(self):
        brief = _brief(readiness_state="green")
        offer = next(a for a in brief["next_actions"] if "Nothing planned today" in a)
        assert "add it to the Intervals calendar" in offer
        assert brief["next_actions"].index(offer) == 0
        assert "same turn" in brief["next_actions"][-1]

    def test_target_above_capacity_warns(self):
        brief = _brief(
            activities=_weeks([500, 520, 300, 520]),
            constraints={
                "typical_weekly_hours": {"median": 6.0},
                "typical_weekly_load": {"p90": 500.0},
            },
        )
        assert "warning" in brief["load"]["next_week_target"]

    def test_taper_race_week(self):
        race = _event(TODAY + timedelta(days=5), "RACE_A", type="Ride")
        brief = _brief(
            events=[race], phase_context={"current_phase": "taper", "source": "derived_from_race"}
        )
        assert brief["load"]["next_week_target"]["load"] == round(540 * 0.45)

    def test_peak_holds_ctl(self):
        brief = _brief(phase_context={"current_phase": "peak", "source": "derived_from_race"})
        assert brief["load"]["next_week_target"]["load"] == 490

    def test_amber_swaps_a_hard_day(self):
        hard = _event(TODAY, "WORKOUT", type="Ride", icu_intensity=92.0, icu_training_load=90)
        brief = _brief(events=[hard], readiness_state="amber")
        assert brief["today"]["action"] == "swap_hard_for_endurance"
        assert brief["today"]["planned"][0]["intensity_factor"] == 0.92

    def test_unknown_readiness_asks(self):
        brief = _brief(readiness_state="unknown")
        assert brief["today"]["action"] == "ask_before_intensity"
        assert "slept" in brief["next_actions"][0]

    def test_empty_inputs_do_not_raise(self):
        brief = build_coach_brief(
            today=TODAY,
            events=[],
            activities=[],
            phase_context={},
            current_fitness={},
            tolerance={},
            constraints={},
            readiness_state=None,
        )
        assert "next_week_target" not in brief["load"]
        assert brief["today"]["action"] == "ask_before_intensity"


class TestPhaseFixes:
    def test_stale_past_a_race_is_unspecified(self):
        ctx = derive_phase_context([_event(date(2026, 9, 7), "RACE_A")], TODAY)
        assert ctx["source"] == "unspecified"
        assert ctx["last_a_race"]["date"] == "2026-09-07"
        assert "anchor_event_id" not in ctx

    def test_recent_a_race_beats_a_far_future_one(self):
        events = [
            _event(TODAY - timedelta(days=5), "RACE_A"),
            _event(TODAY + timedelta(days=200), "RACE_A"),
        ]
        assert derive_phase_context(events, TODAY)["current_phase"] == "recovery"

    def test_hour_power_flag_reads_any_window_label(self):
        flags = derived_flags(
            ftp=300, power={"d366": {"60m": 250}}, constraints={}, compliance=None
        )
        assert any(f.startswith("60m_to_ftp_gap") for f in flags)


class TestCoachingGuide:
    async def test_default_is_playbook_and_methodology(self):
        text = await get_coaching_guide()
        assert "# Coaching playbook" in text
        assert "# Coaching methodology parameters" in text
        assert "Workout Syntax Reference" not in text

    async def test_topics_as_string_and_unknown(self):
        text = await get_coaching_guide("workout_syntax, event_categories")
        assert "Workout Syntax Reference" in text and "Event Categories" in text
        assert (await get_coaching_guide(["nope"])).startswith("Unknown topic")


class TestFtpCheck:
    def test_short_biased_athlete_keeps_ftp(self):
        # the 20m x 0.95 rule would say 314, but this athlete fades over an hour
        check = ftp_check(
            ftp=300, power={"d90": {"20m": 331, "60m": 274}, "d365": {"20m": 340}}, eftp=None
        )
        assert check["verdict"] == "keep"
        assert check["evidence"]["window"] == "d90"
        assert check["evidence"]["ratio_20m_to_60m"] == 1.21
        assert "estimate" not in check
        assert any("overstates" in n for n in check["notes"])
        assert any("time at threshold" in n for n in check["notes"])

    def test_eftp_wins_over_twenty_minute_rule(self):
        check = ftp_check(ftp=300, power={"d90": {"20m": 331, "60m": 274}}, eftp=304.6)
        assert check["estimate"] == 305
        assert check["estimate_source"] == "eftp"
        assert check["verdict"] == "keep"

    def test_raise_when_twenty_minute_rule_applies(self):
        check = ftp_check(ftp=280, power={"d42": {"20m": 330, "60m": 300}}, eftp=None)
        assert check["estimate"] == 314
        assert check["verdict"] == "raise"

    def test_lower_from_eftp(self):
        check = ftp_check(ftp=300, power={}, eftp=270.0)
        assert check["verdict"] == "lower"
        assert check["diff_pct"] == -10.0

    def test_no_ftp_setting(self):
        assert ftp_check(ftp=None, power={"d90": {"20m": 300}}, eftp=None) == {}


class TestTrainingFocus:
    def test_ranged_focus_note_is_active(self):
        note = _event(
            TODAY - timedelta(days=10),
            "NOTE",
            name="Focus: general fitness",
            end_date_local=(TODAY + timedelta(days=60)).isoformat() + "T00:00:00",
        )
        focus = training_focus([note], TODAY)
        assert focus is not None
        assert focus["name"] == "Focus: general fitness"
        assert focus["review_by"] == (TODAY + timedelta(days=59)).isoformat()

    def test_open_ended_note_expires(self):
        fresh = _event(TODAY - timedelta(days=30), "NOTE", name="focus: gravel fun")
        stale = _event(TODAY - timedelta(days=200), "NOTE", name="Focus: old")
        assert training_focus([fresh], TODAY) is not None
        assert training_focus([stale], TODAY) is None

    def test_other_notes_ignored(self):
        assert training_focus([_event(TODAY, "NOTE", name="Bike fit")], TODAY) is None

    def test_focus_stops_the_race_question(self):
        note = _event(TODAY - timedelta(days=3), "NOTE", name="Focus: general fitness")
        brief = _brief(events=[note])
        assert brief["phase"]["focus"]["name"] == "Focus: general fitness"
        assert "follow_ups" not in brief

    def test_race_question_offers_focus_note(self):
        assert "Focus: " in _brief()["follow_ups"][0]

    def test_focus_quiets_daily_gap_but_not_season(self):
        def race_gap(horizon: int) -> bool:
            items = gaps(
                horizon_days=horizon,
                races=[],
                phase_source="unspecified",
                subjective_empty_days=None,
                has_power=None,
                has_focus=True,
            )
            return any(i["field"] == "calendar.goal_events" for i in items)

        assert not race_gap(90)
        assert race_gap(365)


class TestAwayDays:
    def test_holiday_in_window(self):
        trip = _event(
            TODAY + timedelta(days=9),
            "HOLIDAY",
            name="Thanksgiving",
            end_date_local=(TODAY + timedelta(days=13)).isoformat() + "T00:00:00",
            training_availability="LIMITED",
        )
        later = _event(TODAY + timedelta(days=30), "HOLIDAY")
        workout = _event(TODAY + timedelta(days=2), "WORKOUT")
        away = away_days([later, workout, trip], TODAY)
        assert away == [
            {
                "category": "HOLIDAY",
                "name": "Thanksgiving",
                "start": (TODAY + timedelta(days=9)).isoformat(),
                "end": (TODAY + timedelta(days=12)).isoformat(),
                "training_availability": "LIMITED",
            }
        ]
        assert _brief(events=[trip])["away"][0]["name"] == "Thanksgiving"


class TestTodayFlags:
    def test_caps_at_two_in_priority_order(self):
        brief = _brief(events=[_event(TODAY + timedelta(days=5), "RACE_B", name="Crit")])
        ftp = {"setting": 280, "verdict": "raise", "estimate": 300, "estimate_source": "eftp"}
        subjective = [{"field": "readiness.subjective"}]
        result = today_flags(brief=brief, ftp_check=ftp, gaps=subjective)
        assert len(result["flags"]) == 2
        assert result["flags"][0].startswith("RACE_B Crit")
        assert result["flags"][1].startswith("Recovery week due")
        assert result["flags_more"][0].startswith("FTP setting 280 W looks low")
        assert "How-you-feel" in result["flags_more"][1]

    def test_keep_verdict_is_not_a_flag(self):
        brief = _brief(activities=_weeks([500, 520, 300, 520]))
        result = today_flags(brief=brief, ftp_check={"verdict": "keep"}, gaps=[])
        assert result == {"flags": []}


class TestRecentBreak:
    def _sick(self, start: date, end: date, category: str = "SICK") -> Event:
        return _event(start, category, name="Flu", end_date_local=end.isoformat())

    def test_short_illness_sets_first_week_target(self):
        sick = self._sick(date(2026, 11, 10), date(2026, 11, 14))
        brief = _brief(events=[sick])

        returning = brief["returning"]
        assert returning["rule"] == "short"
        assert returning["days_missed"] == 5
        assert returning["days_since_end"] == 2
        assert returning["rebuild_weeks"] == 1
        assert returning["pre_break_week_load"] == 540
        assert returning["this_week_load_pct"] == 67
        assert brief["load"]["next_week_target"]["load"] == round(540 * 0.67)
        assert "return from sick" in brief["load"]["next_week_target"]["basis"]
        assert any("return week" in a for a in brief["next_actions"])
        assert brief["provenance"]["values"]["returning"]["rule_id"] == "return_from_break.v1"

    def test_long_break_climbs_through_rebuild(self):
        injured = self._sick(date(2026, 10, 30), date(2026, 11, 8), "INJURED")
        brief = _brief(events=[injured])

        returning = brief["returning"]
        assert returning["rule"] == "long"
        assert returning["rebuild_weeks"] == 2
        assert returning["this_rebuild_week"] == 2
        assert returning["this_week_load_pct"] == 75
        assert returning["pre_break_week_load"] == 500
        assert brief["load"]["next_week_target"]["load"] == 375

    def test_two_days_resumes_plan(self):
        brief = _brief(events=[self._sick(date(2026, 11, 13), date(2026, 11, 14))])

        assert brief["returning"]["rule"] == "resume_plan"
        assert "return from" not in brief["load"]["next_week_target"]["basis"]

    def test_open_or_old_windows_are_not_returns(self):
        ongoing = self._sick(date(2026, 11, 14), date(2026, 11, 17))
        old = self._sick(date(2026, 10, 20), date(2026, 10, 25))
        holiday = self._sick(date(2026, 11, 10), date(2026, 11, 14), "HOLIDAY")
        brief = _brief(events=[ongoing, old, holiday])

        assert "returning" not in brief
        assert brief["away"][0]["category"] == "SICK"


class TestUnloggedBreak:
    """Three zero-load weeks with no SICK / INJURED event take the return rule (backlog 8.8)."""

    @staticmethod
    def _build(loads: list[int], **overrides):
        args = {
            "activities": _weeks(loads),
            "phase_context": {"current_phase": "build", "source": "derived_from_race"},
            "events": [_event(TODAY + timedelta(days=60), "RACE_A", type="Ride")],
            "current_fitness": {"ctl": 40.0, "tsb": 20.0},
        }
        args.update(overrides)
        return _brief(**args)

    def test_ongoing_break_starts_the_rebuild_not_the_ctl_ramp(self):
        brief = self._build([500, 520, 540, 0, 0, 0])

        returning = brief["returning"]
        assert returning["category"] == "BREAK"
        assert returning["logged"] is False
        assert returning["zero_load_weeks"] == 3
        # last loaded day Wed 21 Oct; the break runs to yesterday
        assert (returning["start"], returning["end"]) == ("2026-10-22", "2026-11-15")
        assert returning["days_missed"] == 25
        assert returning["rule"] == "long"
        assert returning["rebuild_weeks"] == 4
        assert returning["this_rebuild_week"] == 1
        # the last full week before the break, at the long rule's 50%
        assert returning["pre_break_week_load"] == 520
        target = brief["load"]["next_week_target"]
        assert target["load"] == 260
        assert "return from break (25 days missed)" in target["basis"]
        assert any("No load recorded for 3 weeks" in a for a in brief["next_actions"])
        rule = brief["provenance"]["values"]["returning"]["rule_id"]
        assert rule == "return_from_unlogged_break.v1"

    def test_first_week_back_keeps_the_rebuild(self):
        brief = self._build([500, 520, 540, 0, 0, 0, 300])

        returning = brief["returning"]
        assert returning["end"] == "2026-11-10"  # the day before the first ride back
        assert returning["in_rebuild"] is True
        assert brief["load"]["next_week_target"]["load"] == round(520 * 0.5)
        assert not any("No load recorded" in a for a in brief["next_actions"])

    def test_two_zero_weeks_stay_with_the_cap(self):
        brief = self._build([500, 520, 540, 560, 0, 0])

        assert "returning" not in brief
        # reference = max(0, mean(560, 0, 0)) = 187
        assert brief["load"]["next_week_target"]["load"] == round(187 * 1.3)

    def test_logged_illness_wins(self):
        sick = _event(date(2026, 10, 26), "SICK", name="Flu", end_date_local="2026-11-14")
        brief = self._build([500, 520, 540, 0, 0, 0], events=[sick])

        assert brief["returning"]["category"] == "SICK"
        assert "logged" not in brief["returning"]

    def test_no_load_history_says_the_cap_has_no_reference(self):
        brief = self._build([], current_fitness={"ctl": 10.0, "tsb": 0.0})

        assert "returning" not in brief
        assert "no completed week with load" in brief["load"]["next_week_target"]["basis"]


def _push_error(message: str = "Workout too long for device") -> list[dict[str, str]]:
    return [{"service": "GARMIN", "message": message, "date": "2026-11-16T06:00:00Z"}]


class TestSyncErrors:
    def test_lists_future_workouts_with_push_errors(self):
        today_ride = _event(TODAY, "WORKOUT", name="Threshold", push_errors=_push_error())
        past = _event(TODAY - timedelta(days=1), "WORKOUT", push_errors=_push_error())
        note = _event(TODAY + timedelta(days=1), "NOTE", push_errors=_push_error())
        clean = _event(TODAY + timedelta(days=2), "WORKOUT")
        items = sync_errors([clean, note, past, today_ride], TODAY)
        assert items == [
            {
                "id": today_ride.id,
                "name": "Threshold",
                "date": TODAY.isoformat(),
                "days_out": 0,
                "errors": _push_error(),
            }
        ]

    def test_brief_flags_today_first_and_names_service(self):
        ride = _event(TODAY, "WORKOUT", name="Threshold", push_errors=_push_error())
        brief = _brief(events=[ride, _event(TODAY + timedelta(days=5), "RACE_B", name="Crit")])
        assert brief["sync_errors"][0]["id"] == ride.id
        assert brief["provenance"]["values"]["sync_errors"]["inputs"][0] == "events.push_errors"
        assert any("did not reach" in a for a in brief["next_actions"])
        flags = today_flags(brief=brief, ftp_check=None, gaps=None)["flags"]
        assert flags[0].startswith("Threshold today did not reach GARMIN")
        assert "Workout too long for device" in flags[0]
        assert flags[1].startswith("RACE_B Crit")

    def test_later_sync_failure_waits_in_flags_more(self):
        later = _event(
            TODAY + timedelta(days=4), "WORKOUT", name="Long ride", push_errors=_push_error()
        )
        brief = _brief(events=[later], activities=_weeks([500, 520, 300, 520]))
        result = today_flags(brief=brief, ftp_check=None, gaps=None)
        assert result["flags"][0].startswith("Long ride on ")

    def test_no_errors_no_key(self):
        brief = _brief(events=[_event(TODAY, "WORKOUT")])
        assert "sync_errors" not in brief
        assert "sync_errors" not in brief["provenance"]["values"]


class TestWeekNotes:
    def test_this_and_next_week_by_prefix(self):
        this_week = _event(TODAY, "NOTE", name="Week: build threshold")
        moved = _event(TODAY + timedelta(days=8), "NOTE", name="week: recovery")
        other = _event(TODAY + timedelta(days=1), "NOTE", name="Bike fit")
        focus = _event(TODAY, "NOTE", name="Focus: gravel")
        notes = week_notes([this_week, moved, other, focus], TODAY)
        assert notes == {
            "this_week": {
                "id": this_week.id,
                "name": "Week: build threshold",
                "date": TODAY.isoformat(),
            },
            "next_week": {
                "id": moved.id,
                "name": "week: recovery",
                "date": (TODAY + timedelta(days=8)).isoformat(),
            },
        }

    def test_duplicates_are_named(self):
        first = Event.model_validate(
            {"id": 1, "start_date_local": TODAY.isoformat(), "name": "Week: a", "category": "NOTE"}
        )
        second = Event.model_validate(
            {"id": 2, "start_date_local": TODAY.isoformat(), "name": "Week: b", "category": "NOTE"}
        )
        notes = week_notes([first, second], TODAY)
        assert notes["this_week"]["id"] == 2
        assert notes["this_week"]["duplicate_ids"] == [1]

    def test_brief_always_carries_the_key(self):
        assert _brief()["week_notes"] == {}
        last_week = _event(TODAY - timedelta(days=3), "NOTE", name="Week: old")
        assert _brief(events=[last_week])["week_notes"] == {}
