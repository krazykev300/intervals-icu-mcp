"""Sign in with Intervals.icu: provider, verifier, allowlist and the HTTP path.

The upstream OAuth dance (consent, code exchange) is FastMCP's OAuthProxy and is
not re-tested here. These tests pin what this server adds: who may sign in,
how a token is checked, the scope string Intervals.icu receives, that link
tokens still work beside OAuth, and that a signed-in athlete's calls carry
their own bearer token and never the host's API key.
"""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from asgi_lifespan import LifespanManager
from httpx import Response

from intervals_icu_mcp import oauth
from intervals_icu_mcp.auth import ICUConfig, validate_credentials
from intervals_icu_mcp.client import ICUAPIError, ICUClient
from intervals_icu_mcp.http_auth import starlette_middleware
from intervals_icu_mcp.oauth import (
    IntervalsTokenVerifier,
    allowed_athletes,
    build_auth,
    oauth_enabled,
    scope_string,
)
from intervals_icu_mcp.server import mcp

HOST = {"key": "host-key", "athlete": "i111", "token": "host-link-token"}
FRIEND = {"athlete": "i222", "oauth": "friend-oauth-token"}
STRANGER = {"athlete": "i999", "oauth": "stranger-oauth-token"}


def _oauth_cfg(tmp_path: Path, **overrides: str) -> ICUConfig:
    values = {
        "intervals_icu_api_key": HOST["key"],
        "intervals_icu_athlete_id": HOST["athlete"],
        "intervals_icu_link_token": HOST["token"],
        "intervals_icu_oauth_client_id": "client-123",
        "intervals_icu_oauth_client_secret": "secret-456",
        "intervals_icu_oauth_base_url": "http://localhost",
        "intervals_icu_oauth_allowed_athletes": FRIEND["athlete"],
        "intervals_icu_oauth_state_dir": str(tmp_path / "oauth"),
        "intervals_icu_oauth_jwt_key": "jwt-key-for-tests-0123456789abcdef",
    }
    values.update(overrides)
    return ICUConfig.model_validate(values)


def _athlete_api(respx_mock) -> None:
    """GET /athlete/0 answers for whichever bearer token is sent."""
    who = {FRIEND["oauth"]: FRIEND["athlete"], STRANGER["oauth"]: STRANGER["athlete"]}

    def _me(request: httpx.Request) -> Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        if token in who:
            return Response(200, json={"id": who[token], "name": "Someone"})
        return Response(401, json={"error": "unauthorized"})

    respx_mock.get("/athlete/0").mock(side_effect=_me)


class TestConfiguration:
    def test_off_unless_client_secret_and_url_are_set(self, tmp_path):
        assert oauth_enabled(_oauth_cfg(tmp_path))
        for field in (
            "intervals_icu_oauth_client_id",
            "intervals_icu_oauth_client_secret",
            "intervals_icu_oauth_base_url",
        ):
            cfg = _oauth_cfg(tmp_path, **{field: ""})
            assert not oauth_enabled(cfg)
            assert build_auth(cfg) is None

    def test_allowlist_includes_host_athlete(self, tmp_path):
        cfg = _oauth_cfg(tmp_path, intervals_icu_oauth_allowed_athletes=" i222, i333 ,")
        assert allowed_athletes(cfg) == {"i111", "i222", "i333"}

    def test_refuses_to_start_when_nobody_may_sign_in(self, tmp_path):
        cfg = _oauth_cfg(
            tmp_path, intervals_icu_athlete_id="", intervals_icu_oauth_allowed_athletes=""
        )
        with pytest.raises(ValueError, match="no athlete may sign in"):
            build_auth(cfg)

    def test_scopes_follow_the_tool_profile(self):
        coaching = scope_string("coaching")
        assert coaching == "ACTIVITY:WRITE,WELLNESS:WRITE,CALENDAR:WRITE,LIBRARY:READ,SETTINGS:READ"
        assert " " not in coaching
        assert "SETTINGS:WRITE" in scope_string("full")

    def test_state_dir_is_private(self, tmp_path):
        build_auth(_oauth_cfg(tmp_path))
        assert (tmp_path / "oauth").stat().st_mode & 0o777 == 0o700

    def test_access_token_counts_as_credentials(self):
        cfg = ICUConfig(intervals_icu_athlete_id="i222", intervals_icu_access_token="tok")
        assert validate_credentials(cfg)


class TestUpstreamAuthorizeUrl:
    def test_comma_scopes_and_no_resource_param(self, tmp_path):
        provider = build_auth(_oauth_cfg(tmp_path))
        assert provider is not None
        url = provider._build_upstream_authorize_url(  # pyright: ignore[reportPrivateUsage]
            "txn-1", {"scopes": ["claude-asked-for-this"], "resource": "http://localhost/mcp"}
        )
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == oauth.AUTHORIZE_URL
        assert query["scope"] == [scope_string("coaching")]
        assert query["client_id"] == ["client-123"]
        assert query["redirect_uri"] == ["http://localhost/auth/callback"]
        assert "resource" not in query


class TestTokenVerifier:
    async def test_allowlisted_athlete_is_accepted(self, respx_mock):
        _athlete_api(respx_mock)
        verifier = IntervalsTokenVerifier(allowed=frozenset({FRIEND["athlete"]}))
        token = await verifier.verify_token(FRIEND["oauth"])
        assert token is not None
        assert token.claims["athlete_id"] == FRIEND["athlete"]
        assert token.claims["source"] == oauth.SOURCE_OAUTH

    async def test_athlete_not_on_allowlist_is_rejected(self, respx_mock):
        _athlete_api(respx_mock)
        verifier = IntervalsTokenVerifier(allowed=frozenset({FRIEND["athlete"]}))
        assert await verifier.verify_token(STRANGER["oauth"]) is None

    async def test_token_intervals_rejects_is_rejected(self, respx_mock):
        _athlete_api(respx_mock)
        verifier = IntervalsTokenVerifier(allowed=frozenset({FRIEND["athlete"]}))
        assert await verifier.verify_token("revoked-token") is None

    async def test_result_is_cached(self, respx_mock):
        _athlete_api(respx_mock)
        verifier = IntervalsTokenVerifier(allowed=frozenset({FRIEND["athlete"]}))
        await verifier.verify_token(FRIEND["oauth"])
        await verifier.verify_token(FRIEND["oauth"])
        assert respx_mock.calls.call_count == 1

    async def test_rejected_token_is_forgotten_at_once(self, respx_mock):
        """A 401 on a tool call (athlete disconnected the app) drops the cached sign-in."""
        _athlete_api(respx_mock)
        verifier = IntervalsTokenVerifier(allowed=frozenset({FRIEND["athlete"]}))
        assert await verifier.verify_token(FRIEND["oauth"]) is not None
        respx_mock.get(f"{oauth.API_BASE_URL}/athlete/{FRIEND['athlete']}/gear").mock(
            return_value=Response(401, json={})
        )
        cfg = ICUConfig(
            intervals_icu_athlete_id=FRIEND["athlete"], intervals_icu_access_token=FRIEND["oauth"]
        )
        async with ICUClient(cfg) as client:
            with pytest.raises(ICUAPIError, match="no longer valid"):
                await client._request("GET", f"/athlete/{FRIEND['athlete']}/gear")  # pyright: ignore[reportPrivateUsage]
        before = respx_mock.calls.call_count
        await verifier.verify_token(FRIEND["oauth"])
        assert respx_mock.calls.call_count == before + 1


class TestProviderTokens:
    async def test_link_token_still_authenticates(self, tmp_path, monkeypatch):
        cfg = _oauth_cfg(tmp_path)
        _env(monkeypatch, cfg)
        provider = build_auth(cfg)
        assert provider is not None
        token = await provider.load_access_token(HOST["token"])
        assert token is not None
        assert token.claims["source"] == oauth.SOURCE_LINK

    async def test_unknown_bearer_is_rejected(self, tmp_path):
        provider = build_auth(_oauth_cfg(tmp_path))
        assert provider is not None
        assert await provider.load_access_token("not-a-token") is None


class TestClientBearer:
    async def test_access_token_is_sent_as_bearer(self, respx_mock):
        route = respx_mock.get("/athlete/i222").mock(return_value=Response(200, json={}))
        cfg = ICUConfig(intervals_icu_athlete_id="i222", intervals_icu_access_token="tok")
        async with ICUClient(cfg) as client:
            await client._request("GET", "/athlete/i222")  # pyright: ignore[reportPrivateUsage]
        assert route.calls.last.request.headers["authorization"] == "Bearer tok"

    async def test_forbidden_names_the_sign_in(self, respx_mock):
        respx_mock.get("/athlete/i222/gear").mock(return_value=Response(403, json={}))
        cfg = ICUConfig(intervals_icu_athlete_id="i222", intervals_icu_access_token="tok")
        async with ICUClient(cfg) as client:
            with pytest.raises(ICUAPIError, match="sign-in did not grant"):
                await client._request("GET", "/athlete/i222/gear")  # pyright: ignore[reportPrivateUsage]


# ---------------------------------------------------------------- HTTP, end to end


def _env(monkeypatch: pytest.MonkeyPatch, cfg: ICUConfig) -> None:
    """Request-time code reads .env through load_config(); mirror the test config there."""
    for name, value in cfg.model_dump().items():
        if name.startswith("intervals_icu_") and isinstance(value, str) and value:
            monkeypatch.setenv(name.upper(), value)


@pytest.fixture
def oauth_server(monkeypatch, tmp_path):
    cfg = _oauth_cfg(tmp_path)
    _env(monkeypatch, cfg)
    provider = build_auth(cfg)
    assert provider is not None

    original = oauth.OAuthProxy.load_access_token

    async def _jwt_or_test_token(self, token: str):
        # Stand-in for the consent + code exchange: a test token goes straight
        # to the real verifier, as an issued FastMCP JWT would after the swap.
        if token in (FRIEND["oauth"], STRANGER["oauth"]):
            return await self._token_validator.verify_token(token)
        return await original(self, token)

    monkeypatch.setattr(oauth.OAuthProxy, "load_access_token", _jwt_or_test_token)
    monkeypatch.setattr(mcp, "auth", provider)
    return provider


def _rpc(resp: httpx.Response) -> dict:
    assert resp.status_code == 200, resp.text
    if resp.headers.get("content-type", "").startswith("application/json"):
        return resp.json()
    for line in resp.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:])
    raise AssertionError(resp.text)


async def _session(client: httpx.AsyncClient, headers: dict[str, str], url: str = "/mcp"):
    init = await client.post(
        url,
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0"},
            },
        },
    )
    _rpc(init)
    if sid := init.headers.get("mcp-session-id"):
        headers = {**headers, "mcp-session-id": sid}
    await client.post(
        url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"}
    )
    return headers


async def _sport_settings_as(headers: dict[str, str], url: str = "/mcp") -> dict:
    app = mcp.http_app(middleware=starlette_middleware(oauth=True))
    base = {"Accept": "application/json, text/event-stream", **headers}
    async with LifespanManager(app) as manager:
        transport = httpx.ASGITransport(app=manager.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://localhost") as client:
            session = await _session(client, base, url)
            resp = await client.post(
                url,
                headers=session,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "icu_get_sport_settings", "arguments": {}},
                },
            )
            return _rpc(resp)


@pytest.fixture
def intervals_api(respx_mock):
    """Record the credential and path of every Intervals.icu call."""
    seen: list[tuple[str, str]] = []
    _athlete_api(respx_mock)

    def _record(request: httpx.Request) -> Response:
        seen.append((request.headers.get("authorization", ""), request.url.path))
        return Response(200, json=[{"id": 1, "types": ["Ride"], "ftp": 200}])

    respx_mock.get(url__regex=r"/athlete/i\d+/sport-settings").mock(side_effect=_record)
    return seen


class TestHttpWithSignIn:
    async def test_no_bearer_gets_401_with_discovery_header(self, oauth_server):
        app = mcp.http_app(middleware=starlette_middleware(oauth=True))
        async with LifespanManager(app) as manager:
            transport = httpx.ASGITransport(app=manager.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                resp = await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    headers={"Accept": "application/json, text/event-stream"},
                )
                meta = await client.get("/.well-known/oauth-protected-resource/mcp")
                server_meta = await client.get("/.well-known/oauth-authorization-server")
        assert resp.status_code == 401
        assert "resource_metadata=" in resp.headers.get("www-authenticate", "")
        assert meta.status_code == 200
        assert server_meta.status_code == 200
        assert server_meta.json()["authorization_endpoint"] == "http://localhost/authorize"

    async def test_signed_in_friend_uses_their_own_token(self, oauth_server, intervals_api):
        result = await _sport_settings_as({"Authorization": f"Bearer {FRIEND['oauth']}"})
        assert "error" not in result, result
        assert intervals_api, "no Intervals call was made"
        for credential, path in intervals_api:
            assert credential == f"Bearer {FRIEND['oauth']}"
            assert path.startswith(f"/api/v1/athlete/{FRIEND['athlete']}/")

    async def test_athlete_not_on_allowlist_is_turned_away(self, oauth_server, intervals_api):
        app = mcp.http_app(middleware=starlette_middleware(oauth=True))
        async with LifespanManager(app) as manager:
            transport = httpx.ASGITransport(app=manager.app)
            async with httpx.AsyncClient(
                transport=transport, base_url="http://localhost"
            ) as client:
                resp = await client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                    headers={
                        "Accept": "application/json, text/event-stream",
                        "Authorization": f"Bearer {STRANGER['oauth']}",
                    },
                )
        assert resp.status_code == 401
        assert not intervals_api

    async def test_link_token_beside_sign_in_uses_host_key(self, oauth_server, intervals_api):
        result = await _sport_settings_as({"Authorization": f"Bearer {HOST['token']}"})
        assert "error" not in result, result
        assert intervals_api
        for credential, path in intervals_api:
            assert credential.startswith("Basic ")
            assert path.startswith(f"/api/v1/athlete/{HOST['athlete']}/")

    async def test_link_token_in_query_still_works(self, oauth_server, intervals_api):
        result = await _sport_settings_as({}, url=f"/mcp?link={HOST['token']}")
        assert "error" not in result, result
        assert intervals_api
