"""Resilience (backlog 5.6): transient retries, per-identity concurrency, OAuth quota."""

import asyncio

import httpx
import pytest
from httpx import Response

from intervals_icu_mcp import client as client_module
from intervals_icu_mcp import request_budget
from intervals_icu_mcp.auth import ICUConfig
from intervals_icu_mcp.client import ICUAPIError, ICUClient
from intervals_icu_mcp.request_budget import AppQuota

CFG = ICUConfig(intervals_icu_api_key="k", intervals_icu_athlete_id="i1")
OAUTH = ICUConfig(
    intervals_icu_api_key="", intervals_icu_athlete_id="i1", intervals_icu_access_token="tok"
)


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []

    async def _sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", _sleep)
    return waited


async def _call(method: str = "GET", config: ICUConfig = CFG) -> Response:
    async with ICUClient(config) as client:
        return await client._request(method, "/athlete/i1/events")  # pyright: ignore[reportPrivateUsage]


class TestTransientRetries:
    async def test_gateway_error_on_a_read_is_retried(self, respx_mock, sleeps):
        route = respx_mock.get("/athlete/i1/events").mock(
            side_effect=[Response(503), Response(502), Response(200, json=[])]
        )
        assert (await _call()).status_code == 200
        assert route.call_count == 3
        assert sleeps == [1.0, 2.0]

    async def test_dropped_connection_on_a_read_is_retried(self, respx_mock, sleeps):
        route = respx_mock.get("/athlete/i1/events").mock(
            side_effect=[httpx.ConnectError("reset"), Response(200, json=[])]
        )
        assert (await _call()).status_code == 200
        assert route.call_count == 2

    async def test_gives_up_after_bounded_retries(self, respx_mock, sleeps):
        route = respx_mock.get("/athlete/i1/events").mock(return_value=Response(504))
        with pytest.raises(ICUAPIError) as err:
            await _call()
        assert err.value.status_code == 504
        assert route.call_count == ICUClient.TRANSIENT_RETRIES + 1

    async def test_writes_are_not_retried(self, respx_mock, sleeps):
        route = respx_mock.post("/athlete/i1/events").mock(return_value=Response(503))
        with pytest.raises(ICUAPIError):
            await _call("POST")
        assert route.call_count == 1
        assert sleeps == []

    async def test_dropped_write_is_not_retried(self, respx_mock, sleeps):
        route = respx_mock.put("/athlete/i1/events").mock(side_effect=httpx.ReadTimeout("slow"))
        with pytest.raises(ICUAPIError, match="Request failed"):
            await _call("PUT")
        assert route.call_count == 1

    async def test_server_500_is_not_retried(self, respx_mock, sleeps):
        route = respx_mock.get("/athlete/i1/events").mock(return_value=Response(500))
        with pytest.raises(ICUAPIError):
            await _call()
        assert route.call_count == 1


class TestConcurrency:
    async def test_one_identity_is_capped(self, respx_mock, monkeypatch):
        monkeypatch.setattr(request_budget, "MAX_CONCURRENT_PER_ATHLETE", 2)
        request_budget._slots.clear()  # pyright: ignore[reportPrivateUsage]
        in_flight = 0
        peak = 0

        async def _slow(request: httpx.Request) -> Response:
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            return Response(200, json=[])

        respx_mock.get("/athlete/i1/events").mock(side_effect=_slow)
        await asyncio.gather(*[_call() for _ in range(6)])
        assert peak == 2

    async def test_identities_do_not_share_a_slot(self):
        request_budget._slots.clear()  # pyright: ignore[reportPrivateUsage]
        other = ICUConfig(intervals_icu_api_key="other", intervals_icu_athlete_id="i1")
        assert request_budget.athlete_slot(CFG) is request_budget.athlete_slot(CFG)
        assert request_budget.athlete_slot(CFG) is not request_budget.athlete_slot(other)


class TestAppQuota:
    def test_warns_once_per_day_at_the_ratio(self):
        quota = AppQuota(daily_limit=10, window_limit=1000, warn_ratio=0.8)
        start = 1_800_000_000.0  # mid-day UTC
        warnings = [quota.record(start + i) for i in range(10)]
        daily = [w for ws in warnings for w in ws if "today" in w]
        assert len(daily) == 1
        assert "8 of 10" in daily[0]

    def test_day_resets_at_utc_midnight(self):
        quota = AppQuota(daily_limit=10, window_limit=1000)
        midnight = 1_800_057_600.0  # a UTC midnight
        for i in range(5):
            quota.record(midnight - 10 + i)
        quota.record(midnight + 1)
        assert quota.snapshot(midnight + 2)["today"] == 1

    def test_rolling_window_warns_and_rearms(self):
        quota = AppQuota(daily_limit=10_000, window_limit=5, window_seconds=60, warn_ratio=0.8)
        first = [quota.record(100.0 + i) for i in range(5)]
        assert sum(1 for ws in first for w in ws if "minutes" in w) == 1
        assert quota.snapshot(104.0)["last_window"] == 5
        assert quota.snapshot(500.0)["last_window"] == 0
        later = [quota.record(500.0 + i) for i in range(4)]
        assert sum(1 for ws in later for w in ws if "minutes" in w) == 1

    async def test_only_oauth_requests_count(self, respx_mock, monkeypatch):
        quota = AppQuota()
        monkeypatch.setattr(client_module, "app_quota", quota)
        respx_mock.get("/athlete/i1/events").mock(return_value=Response(200, json=[]))
        await _call(config=CFG)
        assert quota.snapshot()["today"] == 0
        await _call(config=OAUTH)
        assert quota.snapshot()["today"] == 1

    async def test_retries_count_against_the_quota(self, respx_mock, monkeypatch, sleeps):
        quota = AppQuota()
        monkeypatch.setattr(client_module, "app_quota", quota)
        respx_mock.get("/athlete/i1/events").mock(
            side_effect=[Response(503), Response(200, json=[])]
        )
        await _call(config=OAUTH)
        assert quota.snapshot()["today"] == 2
