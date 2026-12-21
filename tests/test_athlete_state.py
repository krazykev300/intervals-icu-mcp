"""Tests for athlete-state compute helpers and the composite tool."""

from __future__ import annotations

import json
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import Response

from intervals_icu_mcp.coaching.athlete_state import (
    DEFAULT_INCLUDE,
    _durability_cache,
    get_athlete_state,
)
from intervals_icu_mcp.coaching.athlete_state_compute import (
    current_fitness,
    derive_phase_context,
    durability_from_streams,
    fitness_points,
    gaps,
    readiness_block,
    tsb_tolerance,
    weekly_fitness_series,
)
from intervals_icu_mcp.models import Event, Wellness
from intervals_icu_mcp.tools.athlete_state import get_athlete_state as registered_athlete_state


def _ctx(config):
    ctx = MagicMock()
    ctx.get_state = AsyncMock(return_value=config)
    return ctx


def _daily_tsb(start: date, values: list[float]) -> list[dict]:
    return [
        {"date": (start + timedelta(days=i)).isoformat(), "ctl": 80.0, "atl": 80.0 - v, "tsb": v}
        for i, v in enumerate(values)
    ]


class TestTsbTolerance:
    def test_eight_excursions_median_three_day_recovery(self):
        """Spec case: eight sub-25 dips that recover in three days."""
        start = date(2026, 1, 1)
        values: list[float] = []
        # 16 weeks: every other week a 2-day -30 dip, recover to -8 on day 3.
        for week in range(16):
            if week % 2 == 0:
                values.extend([-30.0, -30.0, -12.0, -8.0, 2.0, 4.0, 5.0])
            else:
                values.extend([5.0] * 7)
        daily = _daily_tsb(start, values)
        result = tsb_tolerance(daily)
        assert result["min_observed"] == -30.0
        assert result["excursions_below_-25"] == 8
        assert result["median_days_to_recover"] == 3.0


class TestPhaseContext:
    def test_derived_from_future_race_a(self):
        today = date(2026, 9, 16)
        events = [
            Event.model_validate(
                {
                    "id": 1,
                    "start_date_local": "2026-10-04",
                    "name": "Diablo",
                    "category": "RACE_A",
                    "type": "Ride",
                }
            )
        ]
        ctx = derive_phase_context(events, today)
        assert ctx["source"] == "derived_from_race"
        assert ctx["current_phase"] == "peak"
        assert ctx["anchor_event_id"] == 1

    def test_atp_plan_wins(self):
        today = date(2026, 9, 16)
        events = [
            Event.model_validate(
                {
                    "id": 9,
                    "start_date_local": "2026-08-01",
                    "end_date_local": "2026-10-01",
                    "name": "Season",
                    "category": "PLAN",
                    "tags": ["Build"],
                }
            ),
            Event.model_validate(
                {
                    "id": 1,
                    "start_date_local": "2026-10-04",
                    "name": "Diablo",
                    "category": "RACE_A",
                }
            ),
        ]
        ctx = derive_phase_context(events, today)
        assert ctx["source"] == "atp"
        assert ctx["current_phase"] == "build"

    def test_unspecified_without_race_or_atp(self):
        ctx = derive_phase_context([], date(2026, 9, 16))
        assert ctx["source"] == "unspecified"
        assert ctx["current_phase"] is None


class TestFitnessSeries:
    def test_weekly_downsample_and_current(self):
        today = date(2026, 1, 14)
        records = [
            Wellness.model_validate({"id": "2026-01-05", "ctl": 80.0, "atl": 70.0, "tsb": 10.0}),
            Wellness.model_validate({"id": "2026-01-12", "ctl": 82.0, "atl": 75.0, "tsb": 7.0}),
            Wellness.model_validate({"id": "2026-01-14", "ctl": 83.0, "atl": 76.0, "tsb": 7.0}),
        ]
        daily = fitness_points(records, today)
        weekly = weekly_fitness_series(daily)
        assert len(weekly) == 2
        current = current_fitness(daily, today)
        assert current["ctl"] == 83.0


class TestGaps:
    def test_no_a_race_is_high_for_year_out(self):
        items = gaps(
            horizon_days=365,
            races=[],
            phase_source="unspecified",
            subjective_empty_days=None,
            has_power=None,
        )
        fields = {item["field"] for item in items}
        assert "calendar.goal_events" in fields
        assert "calendar.phase_context" in fields
        assert any(item["severity"] == "high" for item in items)

    def test_missing_atp_is_not_a_gap_when_phase_derived(self):
        items = gaps(
            horizon_days=90,
            races=[{"category": "RACE_A"}],
            phase_source="derived_from_race",
            subjective_empty_days=0,
            has_power=True,
        )
        assert items == []

    def test_unknown_readiness_is_a_gap(self):
        items = gaps(
            horizon_days=90,
            races=[{"category": "RACE_A"}],
            phase_source="derived_from_race",
            subjective_empty_days=0,
            has_power=True,
            readiness_state="unknown",
        )
        assert any(item["field"] == "readiness.signals" for item in items)


class TestReadiness:
    def test_ctl_and_rhr_only_today_is_unknown_not_green(self):
        today = date(2026, 9, 16)
        records = [
            Wellness.model_validate(
                {
                    "id": "2026-09-15",
                    "ctl": 89.0,
                    "hrv": 61.0,
                    "restingHR": 43,
                    "sleepSecs": 7 * 3600,
                }
            ),
            Wellness.model_validate(
                {
                    "id": "2026-09-16",
                    "ctl": 88.9,
                    "atl": 94.7,
                    "restingHR": 43,
                }
            ),
        ]
        block = readiness_block(records, today)
        assert block["readiness_state"] == "unknown"
        assert block["gating"] == "do_not_treat_as_green"
        assert "hrv" in block["missing_today"]
        assert "sleep" in block["missing_today"]
        assert "2026-09-16" in block["days_missing_hrv_and_sleep"]

    def test_does_not_reuse_yesterdays_complete_row(self):
        today = date(2026, 9, 17)
        records = [
            Wellness.model_validate(
                {
                    "id": "2026-09-15",
                    "ctl": 89.0,
                    "hrv": 61.0,
                    "restingHR": 43,
                    "sleepSecs": 7 * 3600,
                }
            ),
            Wellness.model_validate({"id": "2026-09-17", "ctl": 88.2, "atl": 90.3}),
        ]
        block = readiness_block(records, today)
        assert block["as_of"] == "2026-09-17"
        assert block["readiness_state"] == "unknown"
        assert "today" not in block.get("hrv", {})

    def test_today_complete_is_a_color(self):
        today = date(2026, 9, 15)
        records = [
            Wellness.model_validate(
                {
                    "id": (today - timedelta(days=i)).isoformat(),
                    "ctl": 80.0,
                    "hrv": 50.0,
                    "restingHR": 48,
                    "sleepSecs": 7 * 3600,
                }
            )
            for i in range(20)
        ]
        block = readiness_block(records, today)
        assert block["readiness_state"] in {"green", "amber", "red"}
        assert "gating" not in block


class TestDurability:
    def test_fresh_bin_from_short_trace(self):
        watts = [300.0] * 1300
        result = durability_from_streams([watts])
        assert result["bins_kj"] == [0, 1000, 2000, 3000]
        assert result["curves_by_bin"]["0"]["5m"] == 300
        assert result["curves_by_bin"]["0"]["20m"] == 300


class TestGetAthleteStateTool:
    def test_tool_surface_delegates_to_coaching_package(self):
        assert registered_athlete_state is get_athlete_state

    @patch("intervals_icu_mcp.coaching.athlete_state.date")
    async def test_composite_success(self, mock_date, mock_config, respx_mock):
        today = date(2026, 9, 16)
        mock_date.today.return_value = today
        wellness = []
        for i in range(40):
            day = today - timedelta(days=39 - i)
            wellness.append(
                {
                    "id": day.isoformat(),
                    "ctl": 80.0 + i * 0.1,
                    "atl": 82.0,
                    "tsb": -2.0,
                    "rampRate": 0.5,
                    "hrv": 50.0,
                    "restingHR": 48,
                    "sleepSecs": 7 * 3600,
                    "mood": 4,
                }
            )
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=wellness))
        respx_mock.get("/athlete/i123456/events").mock(
            return_value=Response(
                200,
                json=[
                    {
                        "id": 10,
                        "start_date_local": "2026-10-04",
                        "name": "Diablo Challenge",
                        "category": "RACE_A",
                        "type": "Ride",
                        "moving_time": 4200,
                    },
                    {
                        "id": 11,
                        "start_date_local": "2026-09-17",
                        "name": "Endurance",
                        "category": "WORKOUT",
                        "type": "Ride",
                        "icu_training_load": 80,
                        "icu_intensity": 0.70,
                    },
                ],
            )
        )
        respx_mock.get("/athlete/i123456/activities").mock(
            return_value=Response(
                200,
                json=[
                    {
                        "id": "a1",
                        "start_date_local": "2026-09-10T08:00:00",
                        "name": "Ride",
                        "type": "Ride",
                        "moving_time": 7200,
                        "normalized_power": 210,
                        "icu_training_load": 90,
                        "icu_intensity": 0.72,
                    },
                    {
                        "id": "strava-stub",
                        "start_date_local": "2026-09-11T08:00:00",
                        "name": "Restricted Ride",
                        "type": "Ride",
                        "source": "STRAVA",
                    },
                ],
            )
        )
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(
                200,
                json={
                    "list": [
                        {
                            "days": 42,
                            "secs": [5, 60, 300, 1200, 3600],
                            "values": [1000, 500, 360, 330, 260],
                        },
                        {
                            "days": 90,
                            "secs": [5, 60, 300, 1200, 3600],
                            "values": [1010, 510, 365, 332, 262],
                        },
                        {
                            "days": 365,
                            "secs": [5, 60, 300, 1200, 3600],
                            "values": [1022, 550, 370, 338, 268],
                        },
                    ]
                },
            )
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(
            return_value=Response(
                200,
                json=[{"id": 1, "types": ["Ride"], "ftp": 321, "lthr": 165}],
            )
        )

        result = await get_athlete_state(ctx=_ctx(mock_config), horizon_days=90)
        response = json.loads(result)
        data = response["data"]
        assert data["athlete_id"] == "i123456"
        assert "tsb_tolerance" in data["fitness_form"]
        assert data["power_profile"]["estimated_ftp"] == 321
        assert data["power_profile"]["ftp_source"] == "sport_settings"
        assert data["power_profile"]["curves"]["d365"]["60m"] == 268
        assert data["calendar"]["goal_events"][0]["category"] == "RACE_A"
        assert data["phase_context"]["source"] == "derived_from_race"
        assert data["readiness"]["readiness_state"] in {"green", "amber", "red"}
        assert "unknown" != data["readiness"]["readiness_state"]
        assert "compliance" in data
        flags = response["analysis"]["derived_flags"]
        assert any("60m_to_ftp_gap" in flag for flag in flags)
        ftp = response["analysis"]["ftp_check"]
        assert ftp["setting"] == 321
        assert ftp["verdict"] in {"keep", "raise", "lower"}
        assert len(response["analysis"]["coach_brief"]["flags"]) <= 2
        provenance = response["analysis"]["coach_brief"]["provenance"]
        assert provenance["engine_version"] == "1.3.0"
        assert provenance["kb_version"] == "1.7.0"
        assert provenance["data_quality"]["excluded_activity_ids"] == ["strava-stub"]
        assert any(item["field"] == "activities.source" for item in response["analysis"]["gaps"])
        assert not any(
            item["field"] == "calendar.goal_events" for item in response["analysis"]["gaps"]
        )

    async def test_validation_unknown_include(self, mock_config):
        result = await get_athlete_state(include=["bananas"], ctx=_ctx(mock_config))
        response = json.loads(result)
        assert response["error"]["type"] == "validation_error"

    async def test_year_out_gaps_without_a_race(self, mock_config, respx_mock):
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/events").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/activities").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(200, json={"list": []})
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(return_value=Response(200, json=[]))

        result = await get_athlete_state(horizon_days=365, ctx=_ctx(mock_config))
        response = json.loads(result)
        fields = {item["field"] for item in response["analysis"]["gaps"]}
        assert "calendar.goal_events" in fields
        assert "calendar.phase_context" in fields

    async def test_failed_calendar_makes_a_partial_brief(
        self, mock_config, respx_mock, monkeypatch
    ):
        from intervals_icu_mcp import client as client_module

        async def _no_sleep(_seconds: float) -> None:
            return None

        monkeypatch.setattr(client_module.asyncio, "sleep", _no_sleep)
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/events").mock(return_value=Response(503))
        respx_mock.get("/athlete/i123456/activities").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(200, json={"list": []})
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(return_value=Response(200, json=[]))

        result = await get_athlete_state(ctx=_ctx(mock_config))
        response = json.loads(result)
        brief = response["analysis"]["coach_brief"]
        assert brief["partial"]["failed_sources"] == ["events"]
        assert "calendar" in brief["partial"]["affects"]["events"]
        assert brief["next_actions"][0].startswith("Intervals.icu did not return events")
        assert not any(a.startswith("Nothing planned today") for a in brief["next_actions"])
        assert brief["flags"][0] == "Partial brief: no events from Intervals.icu."
        assert "fetch.events" in brief["provenance"]["missing_inputs"]
        assert response["metadata"]["partial_errors"][0].startswith("events:")

    async def test_new_athlete_gets_onboarding_first(self, mock_config, respx_mock):
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/events").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/activities").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(200, json={"list": []})
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(return_value=Response(200, json=[]))

        response = json.loads(await get_athlete_state(ctx=_ctx(mock_config)))
        brief = response["analysis"]["coach_brief"]
        assert brief["onboarding"]["questions"][0]["id"] == "goal"
        assert brief["next_actions"][0].startswith("New to this coach")
        assert "follow_ups" not in brief
        assert brief["provenance"]["values"]["onboarding"]["rule_id"] == "onboarding_audit.v1"

    async def test_failed_calendar_does_not_start_onboarding(self, mock_config, respx_mock):
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/events").mock(return_value=Response(500))
        respx_mock.get("/athlete/i123456/activities").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(200, json={"list": []})
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(return_value=Response(200, json=[]))

        response = json.loads(await get_athlete_state(ctx=_ctx(mock_config)))
        assert response["metadata"]["partial_errors"][0].startswith("events:")
        assert "onboarding" not in response["analysis"]["coach_brief"]

    async def test_coach_written_week_ends_onboarding(self, mock_config, respx_mock):
        coach_event = {
            "id": 7,
            "start_date_local": "2026-11-20T00:00:00",
            "category": "WORKOUT",
            "name": "Endurance",
            "external_id": "coach-abc",
        }
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/events").mock(
            return_value=Response(200, json=[coach_event])
        )
        respx_mock.get("/athlete/i123456/activities").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(200, json={"list": []})
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(return_value=Response(200, json=[]))

        response = json.loads(await get_athlete_state(ctx=_ctx(mock_config)))
        assert "onboarding" not in response["analysis"]["coach_brief"]

    async def test_durability_include_bins_from_streams(self, mock_config, respx_mock):
        _durability_cache.clear()
        respx_mock.get("/athlete/i123456/activities").mock(
            return_value=Response(
                200,
                json=[
                    {
                        "id": "long1",
                        "start_date_local": "2026-09-10T08:00:00",
                        "name": "Long",
                        "type": "Ride",
                        "moving_time": 10800,
                        "icu_training_load": 200,
                    }
                ],
            )
        )
        respx_mock.get("/activity/long1/streams.json").mock(
            return_value=Response(
                200,
                json=[{"type": "watts", "data": [250] * 1300}],
            )
        )

        result = await get_athlete_state(include=["durability"], ctx=_ctx(mock_config))
        response = json.loads(result)
        durability = response["data"]["power_profile"]["durability"]
        assert durability["curves_by_bin"]["0"]["5m"] == 250

    async def test_power_only_call_uses_eftp(self, mock_config, respx_mock):
        """ftp_check must match the default call: eFTP lives on wellness sportInfo."""
        today = date.today().isoformat()
        respx_mock.get("/athlete/i123456/wellness").mock(
            return_value=Response(
                200, json=[{"id": today, "sportInfo": [{"type": "Ride", "eftp": 313.4}]}]
            )
        )
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(
                200,
                json={"list": [{"days": 91, "secs": [1200, 3600], "values": [331, 274]}]},
            )
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(
            return_value=Response(200, json=[{"id": 1, "types": ["Ride"], "ftp": 300}])
        )

        payload = json.loads(
            await get_athlete_state(include=["power_profile"], ctx=_ctx(mock_config))
        )
        check = payload["analysis"]["ftp_check"]
        assert check["estimate"] == 313
        assert check["estimate_source"] == "eftp"
        assert check["verdict"] == "keep"

    @patch("intervals_icu_mcp.coaching.athlete_state.date")
    async def test_restricted_include_keeps_default_analysis(
        self, mock_date, mock_config, respx_mock
    ):
        """A narrow include trims data; the brief and gaps must match the default call."""
        today = date(2026, 9, 16)
        mock_date.today.return_value = today
        wellness = []
        activities = []
        for i in range(60):
            day = today - timedelta(days=59 - i)
            load = 0 if day.weekday() == 0 or day == today else 70
            wellness.append(
                {
                    "id": day.isoformat(),
                    "ctl": 70.0 + i * 0.2,
                    "atl": 75.0,
                    "tsb": -5.0,
                    "ctlLoad": load,
                    "hrv": 50.0,
                    "restingHR": 48,
                    "sleepSecs": 7 * 3600,
                }
            )
            if load:
                activities.append(
                    {
                        "id": f"a{i}",
                        "start_date_local": f"{day.isoformat()}T08:00:00",
                        "name": "Ride",
                        "type": "Ride",
                        "moving_time": 5400,
                        "icu_training_load": load,
                    }
                )
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=wellness))
        respx_mock.get("/athlete/i123456/events").mock(
            return_value=Response(
                200,
                json=[
                    {
                        "id": 11,
                        "start_date_local": today.isoformat(),
                        "name": "Z2 Endurance 1h15",
                        "category": "WORKOUT",
                        "type": "Ride",
                        "icu_training_load": 60,
                    }
                ],
            )
        )
        respx_mock.get("/athlete/i123456/activities").mock(
            return_value=Response(200, json=activities)
        )
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(
                200, json={"list": [{"days": 42, "secs": [1200, 3600], "values": [300, 250]}]}
            )
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(
            return_value=Response(200, json=[{"id": 1, "types": ["Ride"], "ftp": 300}])
        )

        default = json.loads(await get_athlete_state(ctx=_ctx(mock_config)))
        brief = default["analysis"]["coach_brief"]
        assert brief["today"]["planned"], "fixture must plan a workout today"
        assert brief["load"]["next_week_target"]
        assert brief["provenance"]["data_quality"]["activities_checked"] == len(activities)
        assert not any("mismatch" in g.get("message", "") for g in default["analysis"]["gaps"])

        for include in (
            ["fitness_form", "readiness"],
            ["fitness_form"],
            ["calendar"],
            ["power_profile"],
            ["athlete_constraints"],
        ):
            narrow = json.loads(await get_athlete_state(include=include, ctx=_ctx(mock_config)))
            assert narrow["analysis"] == default["analysis"], include
            assert set(narrow["data"]) & set(DEFAULT_INCLUDE) == set(include), include


class TestAthleteTimezone:
    async def test_today_follows_profile_timezone(self, mock_config, respx_mock):
        """Server clock may be UTC; the athlete's date comes from their Intervals timezone."""
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from intervals_icu_mcp.coaching.athlete_state import _timezone_cache

        _timezone_cache.clear()
        respx_mock.get("/athlete/i123456").mock(
            return_value=Response(200, json={"id": "i123456", "timezone": "Pacific/Kiritimati"})
        )
        respx_mock.get("/athlete/i123456/wellness").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/events").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/activities").mock(return_value=Response(200, json=[]))
        respx_mock.get("/athlete/i123456/power-curves").mock(
            return_value=Response(200, json={"list": []})
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(return_value=Response(200, json=[]))

        payload = json.loads(await get_athlete_state(ctx=_ctx(mock_config)))
        _timezone_cache.clear()
        expected = datetime.now(ZoneInfo("Pacific/Kiritimati")).date()
        assert payload["data"]["timezone"] == "Pacific/Kiritimati"
        assert payload["data"]["date"] == expected.isoformat()
        assert payload["data"]["weekday"] == expected.strftime("%A")
        assert payload["analysis"]["coach_brief"]["today"]["date"] == expected.isoformat()

    async def test_evening_session_west_of_utc_stays_on_its_local_day(
        self, mock_config, respx_mock, monkeypatch
    ):
        """17:40 in Los Angeles is 01:40 UTC the next day; load stays on the local day.

        Mirrors a live report: a strength session (fatigue-only load, so ctlLoad 0 and
        atlLoad 35) and today's planned ride already in today's ctlLoad. Neither is a
        load/activity gap, and the session stays in the coach models.
        """
        from datetime import date

        from intervals_icu_mcp.coaching import athlete_state

        async def _today(_client, _athlete_id):
            return date(2026, 12, 1), "America/Los_Angeles"

        monkeypatch.setattr(athlete_state, "_athlete_today", _today)
        respx_mock.get("/athlete/i123456/wellness").mock(
            return_value=Response(
                200,
                json=[
                    {"id": "2026-11-29", "ctl": 68.0, "atl": 74.5, "ctlLoad": 191, "atlLoad": 191},
                    {"id": "2026-11-30", "ctl": 66.4, "atl": 69.2, "ctlLoad": 0, "atlLoad": 35},
                    {"id": "2026-12-01", "ctl": 65.9, "atl": 66.4, "ctlLoad": 48, "atlLoad": 48},
                ],
            )
        )
        respx_mock.get("/athlete/i123456/events").mock(
            return_value=Response(
                200,
                json=[
                    {
                        "id": 9,
                        "start_date_local": "2026-11-30T00:00:00",
                        "category": "WORKOUT",
                        "type": "WeightTraining",
                        "name": "Strength",
                        "icu_training_load": 35,
                    }
                ],
            )
        )
        respx_mock.get("/athlete/i123456/activities").mock(
            return_value=Response(
                200,
                json=[
                    {
                        "id": "i2",
                        "start_date_local": "2026-11-30T17:40:16",
                        "start_date": "2026-12-01T01:40:16Z",
                        "type": "WeightTraining",
                        "moving_time": 2721,
                        "icu_training_load": 35,
                        "average_heartrate": 92,
                    },
                    {
                        "id": "i1",
                        "start_date_local": "2026-11-29T13:31:01",
                        "start_date": "2026-11-29T21:31:01Z",
                        "type": "Ride",
                        "distance": 62869,
                        "moving_time": 9158,
                        "icu_training_load": 191,
                        "average_watts": 212,
                        "average_heartrate": 145,
                    },
                ],
            )
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(
            return_value=Response(
                200, json=[{"id": 1, "types": ["Ride", "WeightTraining"], "ftp": 300, "lthr": 165}]
            )
        )

        payload = json.loads(
            await get_athlete_state(
                include=["fitness_form", "compliance", "athlete_constraints"],
                lookback_days=7,
                ctx=_ctx(mock_config),
            )
        )

        gaps = {gap["field"]: gap for gap in payload["analysis"]["gaps"]}
        assert "fitness.daily_load" not in gaps
        quality = payload["analysis"]["coach_brief"]["provenance"]["data_quality"]
        assert "i2" not in quality["excluded_activity_ids"]
        weeks = {w["week_start"]: w for w in payload["data"]["compliance"]["weekly"]}
        assert weeks["2026-11-30"]["actual_load"] == 35.0
        assert weeks["2026-11-30"]["sessions_completed"] == 1


class TestActivityWindow:
    def test_weekly_constraints_count_only_complete_weeks_in_the_window(self):
        from intervals_icu_mcp.coaching.athlete_state_compute import observed_constraints
        from intervals_icu_mcp.models import ActivitySummary

        def ride(day: str, hours: float, load: float) -> ActivitySummary:
            return ActivitySummary.model_validate(
                {
                    "id": day,
                    "start_date_local": f"{day}T08:00:00",
                    "type": "Ride",
                    "moving_time": int(hours * 3600),
                    "icu_training_load": load,
                }
            )

        # Today Tue 2026-12-01, lookback 21 days: window starts Tue 2026-11-10.
        activities = [
            ride("2026-11-11", 0.5, 30),  # partial first week (Mon 11-09 < window start)
            ride("2026-11-16", 8.0, 400),  # complete week
            ride("2026-11-23", 10.0, 500),  # complete week
            ride("2026-11-30", 1.0, 60),  # current, unfinished week
        ]
        result = observed_constraints(activities, 21, today=date(2026, 12, 1))
        assert result["typical_weekly_hours"] == {"min": 8.0, "max": 10.0, "median": 9.0}
        assert result["max_single_day_load_observed"] == 500.0
        assert "activities_from" not in result

        # A truncated fetch narrows the window to the days it covered.
        result = observed_constraints(
            activities, 21, today=date(2026, 12, 1), activities_from=date(2026, 11, 20)
        )
        assert result["typical_weekly_hours"] == {"min": 10.0, "max": 10.0, "median": 10.0}
        assert result["activities_from"] == "2026-11-20"

    async def test_activity_fetch_scales_with_lookback(self, mock_config, respx_mock, monkeypatch):
        from intervals_icu_mcp.coaching import athlete_state

        async def _today(_client, _athlete_id):
            return date(2026, 12, 1), "America/Los_Angeles"

        monkeypatch.setattr(athlete_state, "_athlete_today", _today)
        route = respx_mock.get("/athlete/i123456/activities").mock(
            return_value=Response(200, json=[])
        )
        respx_mock.get("/athlete/i123456/sport-settings").mock(return_value=Response(200, json=[]))

        await get_athlete_state(
            include=["athlete_constraints"], lookback_days=365, ctx=_ctx(mock_config)
        )
        assert route.calls.last.request.url.params["limit"] == str(
            365 * athlete_state.ACTIVITIES_PER_LOOKBACK_DAY
        )

        await get_athlete_state(
            include=["athlete_constraints"], lookback_days=30, ctx=_ctx(mock_config)
        )
        assert route.calls.last.request.url.params["limit"] == str(athlete_state.ACTIVITY_LIMIT)
