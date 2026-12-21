"""Onboarding (backlog 2.4): new-athlete detection, data audit, interview queue."""

from datetime import date, datetime, timedelta

from intervals_icu_mcp.coaching.onboarding import (
    data_audit,
    interview_questions,
    is_new_to_coach,
    onboarding_block,
)
from intervals_icu_mcp.models import ActivitySummary, Event, SportSettings, Wellness

TODAY = date(2026, 11, 18)  # a Wednesday


def _ride(day: date, **extra) -> ActivitySummary:
    return ActivitySummary.model_validate(
        {
            "id": f"a{day.toordinal()}{len(extra)}",
            "start_date_local": datetime(day.year, day.month, day.day, 8).isoformat(),
            "type": "Ride",
            "moving_time": 3600,
            "icu_training_load": 60,
            **extra,
        }
    )


def _event(**extra) -> Event:
    return Event.model_validate(
        {"id": 1, "start_date_local": TODAY.isoformat(), "category": "WORKOUT", **extra}
    )


class TestNewToCoach:
    def test_plain_calendar_is_new(self):
        assert is_new_to_coach([_event(name="Group ride")])
        assert is_new_to_coach([])

    def test_coach_external_id_or_role_tag_ends_it(self):
        assert not is_new_to_coach([_event(external_id="coach-abc123")])
        assert not is_new_to_coach([_event(tags=["role:key", "threshold"])])


class TestAudit:
    def test_counts_what_is_there(self):
        activities = [
            _ride(TODAY - timedelta(days=20), icu_average_watts=200, average_heartrate=140),
            _ride(TODAY - timedelta(days=13), average_heartrate=135),
            _ride(TODAY - timedelta(days=1)),  # this week: not a completed week
            ActivitySummary.model_validate(
                {
                    "id": "s1",
                    "start_date_local": datetime(2026, 11, 10, 7).isoformat(),
                    "type": "Run",
                    "source": "STRAVA",
                }
            ),
        ]
        wellness = [
            Wellness.model_validate({"id": (TODAY - timedelta(days=i)).isoformat(), "hrv": 60.0})
            for i in range(3)
        ] + [Wellness.model_validate({"id": TODAY.isoformat(), "sleepSecs": 25000})]
        settings = [SportSettings.model_validate({"id": 1, "type": "Ride", "ftp": 250})]
        audit = data_audit(
            activities=activities,
            wellness=wellness,
            settings=settings,
            today=TODAY,
            lookback_days=180,
        )
        assert audit["history"]["activities"] == 3
        assert audit["history"]["weeks_with_training"] == 2
        assert audit["history"]["sports"] == {"Ride": 3}
        assert audit["power"] == {"rides": 3, "with_power": 1}
        assert audit["heart_rate"] == {"activities": 3, "with_hr": 2}
        assert audit["wellness_days"]["hrv"] == 3
        assert audit["wellness_days"]["sleep"] == 1
        assert audit["thresholds"] == {"set": {"Ride": {"ftp": 250}}}
        assert audit["strava_only"]["activities"] == 1

    def test_missing_threshold_is_named(self):
        audit = data_audit(
            activities=[_ride(TODAY - timedelta(days=3))],
            wellness=[],
            settings=[],
            today=TODAY,
            lookback_days=90,
        )
        assert audit["thresholds"]["missing_for"] == ["Ride"]


class TestQuestions:
    def _audit(self, power: int = 0, hr: int = 0) -> dict:
        return {"power": {"rides": 5, "with_power": power}, "heart_rate": {"with_hr": hr}}

    def test_goal_skipped_when_known_and_time_quotes_the_data(self):
        questions = interview_questions(
            audit=self._audit(),
            has_goal=True,
            weekly_hours={"median": 6.5, "min": 4.0, "max": 9.0},
        )
        ids = [q["id"] for q in questions]
        assert ids == ["time", "fixed_sessions", "health", "equipment"]
        assert "about 6.5 h (4-9)" in questions[0]["ask"]

    def test_equipment_asks_only_what_the_data_lacks(self):
        with_kit = interview_questions(audit=self._audit(3, 5), has_goal=False, weekly_hours=None)
        assert with_kit[0]["id"] == "goal"
        assert with_kit[-1]["ask"] == "Do you have an indoor trainer or treadmill?"
        bare = interview_questions(audit=self._audit(), has_goal=False, weekly_hours=None)
        assert "power meter" in bare[-1]["ask"] and "heart-rate strap" in bare[-1]["ask"]

    def test_health_question_screens_age_and_pregnancy(self):
        questions = interview_questions(audit=self._audit(), has_goal=True, weekly_hours=None)
        health = next(q for q in questions if q["id"] == "health")
        assert "pregnancy" in health["ask"] and "18" in health["ask"]


class TestBlock:
    def test_none_once_the_coach_has_written(self):
        block = onboarding_block(
            events=[_event(external_id="coach-1")],
            activities=[],
            wellness=[],
            settings=[],
            today=TODAY,
            lookback_days=180,
            has_goal=False,
            weekly_hours=None,
            privacy_url="https://example.org/privacy",
        )
        assert block is None

    def test_carries_consent_and_privacy_link(self):
        block = onboarding_block(
            events=[],
            activities=[],
            wellness=[],
            settings=[],
            today=TODAY,
            lookback_days=180,
            has_goal=False,
            weekly_hours=None,
            privacy_url="https://example.org/privacy",
        )
        assert block is not None
        assert block["consent"]["privacy_url"] == "https://example.org/privacy"
        assert "not a medical service" in block["consent"]["not_medical"]
        assert block["questions"][0]["id"] == "goal"
