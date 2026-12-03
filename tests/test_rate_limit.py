"""HTTP 429 handling: back off and obey Retry-After (Intervals.icu API terms 9.2)."""

import pytest
from httpx import Response

from intervals_icu_mcp import client as client_module
from intervals_icu_mcp.auth import ICUConfig
from intervals_icu_mcp.client import ICUAPIError, ICUClient, retry_after_seconds

CFG = ICUConfig(intervals_icu_api_key="k", intervals_icu_athlete_id="i1")


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    waited: list[float] = []

    async def _sleep(seconds: float) -> None:
        waited.append(seconds)

    monkeypatch.setattr(client_module.asyncio, "sleep", _sleep)
    return waited


async def _get(path: str = "/athlete/i1") -> Response:
    async with ICUClient(CFG) as client:
        return await client._request("GET", path)  # pyright: ignore[reportPrivateUsage]


async def test_short_retry_after_is_waited_then_retried(respx_mock, sleeps):
    route = respx_mock.get("/athlete/i1").mock(
        side_effect=[Response(429, headers={"Retry-After": "3"}), Response(200, json={})]
    )
    response = await _get()
    assert response.status_code == 200
    assert sleeps == [3.0]
    assert route.call_count == 2


async def test_no_header_backs_off_exponentially(respx_mock, sleeps):
    respx_mock.get("/athlete/i1").mock(
        side_effect=[Response(429), Response(429), Response(200, json={})]
    )
    await _get()
    assert sleeps == [2.0, 4.0]


async def test_gives_up_after_bounded_retries(respx_mock, sleeps):
    route = respx_mock.get("/athlete/i1").mock(return_value=Response(429))
    with pytest.raises(ICUAPIError, match="rate limit") as err:
        await _get()
    assert err.value.status_code == 429
    assert route.call_count == ICUClient.RATE_LIMIT_RETRIES + 1


async def test_long_retry_after_is_not_waited_and_is_reported(respx_mock, sleeps):
    route = respx_mock.get("/athlete/i1").mock(
        return_value=Response(429, headers={"Retry-After": "120"})
    )
    with pytest.raises(ICUAPIError, match="about 120 seconds"):
        await _get()
    assert sleeps == []
    assert route.call_count == 1


def test_retry_after_http_date_in_the_past_is_zero():
    response = Response(429, headers={"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})
    assert retry_after_seconds(response) == 0.0


def test_retry_after_garbage_is_ignored():
    assert retry_after_seconds(Response(429, headers={"Retry-After": "soon"})) is None
