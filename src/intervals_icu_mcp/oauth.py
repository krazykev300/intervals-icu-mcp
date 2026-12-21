"""Sign in with Intervals.icu: OAuth for the shared HTTP server.

Claude's connector sign-in talks OAuth to this server; FastMCP's `OAuthProxy`
handles client registration, the consent screen and token storage, and sends the
athlete on to Intervals.icu to approve access. Every request is then checked
against Intervals.icu with the athlete's own token, and only athletes on the
allowlist get through.

Link tokens keep working on the same `Authorization: Bearer` header, so the
owner and non-Claude clients need no change. OAuth is off unless the client id,
secret and public URL are configured; stdio never uses it.
"""

from __future__ import annotations

import hashlib
import os
import time
import weakref
from pathlib import Path
from typing import Any, cast

import httpx
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.oauth_proxy import OAuthProxy

from .auth import ICUConfig
from .identity import lookup_identity
from .request_budget import app_quota

AUTHORIZE_URL = "https://intervals.icu/oauth/authorize"
TOKEN_URL = "https://intervals.icu/api/oauth/token"
API_BASE_URL = "https://intervals.icu/api/v1"

# Claude.ai / Claude apps send users back here after sign-in.
DEFAULT_CLIENT_REDIRECT_URIS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
)

# Intervals.icu scopes: comma-separated, WRITE implies READ. The coaching tools
# write calendar events, wellness and logged sessions, and read settings
# (profile, sport settings, gear) and the workout library.
SCOPES_BY_PROFILE: dict[str, tuple[str, ...]] = {
    "coaching": (
        "ACTIVITY:WRITE",
        "WELLNESS:WRITE",
        "CALENDAR:WRITE",
        "LIBRARY:READ",
        "SETTINGS:READ",
    ),
    "full": (
        "ACTIVITY:WRITE",
        "WELLNESS:WRITE",
        "CALENDAR:WRITE",
        "LIBRARY:WRITE",
        "SETTINGS:WRITE",
    ),
}

# Claim that marks an AccessToken as an Intervals.icu sign-in (vs. a link token).
SOURCE_OAUTH = "intervals_oauth"
SOURCE_LINK = "link_token"

_VERIFY_CACHE_SECONDS = 300

# Live verifiers, so a 401 from Intervals.icu (the athlete disconnected the app)
# can drop the cached sign-in at once instead of waiting out the cache.
_VERIFIERS: weakref.WeakSet[IntervalsTokenVerifier] = weakref.WeakSet()


def forget_token(token: str) -> None:
    """Stop trusting an Intervals.icu access token Intervals.icu has rejected."""
    for verifier in _VERIFIERS:
        verifier.forget(token)


def oauth_enabled(config: ICUConfig) -> bool:
    """OAuth is on only when the app credentials and public URL are all set."""
    return bool(
        config.intervals_icu_oauth_client_id.strip()
        and config.intervals_icu_oauth_client_secret.strip()
        and config.intervals_icu_oauth_base_url.strip()
    )


def allowed_athletes(config: ICUConfig) -> frozenset[str]:
    """Athlete ids that may sign in: the configured list plus the host's own id."""
    ids = {a.strip() for a in config.intervals_icu_oauth_allowed_athletes.split(",")}
    ids.add(config.intervals_icu_athlete_id.strip())
    return frozenset(a for a in ids if a)


def scope_string(profile: str) -> str:
    return ",".join(SCOPES_BY_PROFILE.get(profile, SCOPES_BY_PROFILE["coaching"]))


class IntervalsTokenVerifier(TokenVerifier):
    """Check an Intervals.icu access token by asking Intervals who it belongs to.

    Intervals.icu tokens are opaque and have no introspection endpoint, so the
    verifier calls `GET /athlete/0` ("the token's athlete"). The allowlist is
    checked on every call, cached or not.
    """

    def __init__(
        self,
        *,
        allowed: frozenset[str],
        cache_ttl_seconds: int = _VERIFY_CACHE_SECONDS,
        timeout_seconds: float = 10.0,
    ) -> None:
        super().__init__()
        self._allowed = allowed
        self._timeout = timeout_seconds
        self._ttl = cache_ttl_seconds
        # sha256(token) -> (expires at, verified token); only successes are kept.
        self._cache: dict[str, tuple[float, AccessToken]] = {}
        _VERIFIERS.add(self)

    @staticmethod
    def _key(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def forget(self, token: str) -> None:
        """Drop a cached verification so the next request asks Intervals.icu again."""
        self._cache.pop(self._key(token), None)

    async def verify_token(self, token: str) -> AccessToken | None:
        key = self._key(token)
        now = time.time()
        hit = self._cache.get(key)
        if hit is not None and hit[0] > now:
            result = hit[1].model_copy(deep=True)
        else:
            self._cache.pop(key, None)
            result = await self._fetch(token)
            if result is None:
                return None
            if self._ttl > 0:
                self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
                self._cache[key] = (now + self._ttl, result.model_copy(deep=True))
        if result.claims.get("athlete_id") not in self._allowed:
            return None
        return result

    async def _fetch(self, token: str) -> AccessToken | None:
        # The check is an OAuth request too, so it counts against the app quota.
        app_quota.record()
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                response = await client.get(
                    f"{API_BASE_URL}/athlete/0",
                    headers={"Authorization": f"Bearer {token}"},
                )
        except httpx.HTTPError:
            return None
        if response.status_code != 200:
            return None
        body: dict[str, Any] = response.json()
        athlete_id = str(body.get("id") or "").strip()
        if not athlete_id:
            return None
        return AccessToken(
            token=token,
            client_id=athlete_id,
            scopes=[],
            expires_at=None,
            claims={
                "source": SOURCE_OAUTH,
                "sub": athlete_id,
                "athlete_id": athlete_id,
                "name": body.get("name"),
            },
        )


class IntervalsOAuthProvider(OAuthProxy):
    """OAuthProxy to Intervals.icu that also accepts this server's link tokens."""

    def get_middleware(self) -> list[Any]:
        """Link-token handling runs outside FastMCP's auth middleware.

        It moves `?link=` / `X-Intervals-Link` into the bearer header before
        FastMCP authenticates the request, and binds the link identity.
        """
        from starlette.middleware import Middleware

        from .http_auth import LinkTokenMiddleware

        inner = cast(list[Any], super().get_middleware())  # pyright: ignore[reportUnknownMemberType]
        return [Middleware(LinkTokenMiddleware, oauth=True), *inner]

    async def load_access_token(self, token: str) -> AccessToken | None:  # type: ignore[override]
        identity = lookup_identity(token)
        if identity is not None:
            return AccessToken(
                token=token,
                client_id=f"link:{identity.name}",
                scopes=[],
                expires_at=None,
                claims={"source": SOURCE_LINK, "identity": identity.name},
            )
        return cast(AccessToken | None, await super().load_access_token(token))


def _client_storage(config: ICUConfig) -> Any | None:
    """Encrypted file store in a directory the host controls, if one is configured."""
    state_dir = config.intervals_icu_oauth_state_dir.strip()
    if not state_dir:
        return None
    from cryptography.fernet import Fernet
    from fastmcp.server.auth.jwt_issuer import derive_jwt_key
    from key_value.aio.stores.filetree import (
        FileTreeStore,
        FileTreeV1CollectionSanitizationStrategy,
        FileTreeV1KeySanitizationStrategy,
    )
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    path = Path(state_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    material = (
        config.intervals_icu_oauth_jwt_key.strip()
        or config.intervals_icu_oauth_client_secret.strip()
    )
    key = derive_jwt_key(high_entropy_material=material, salt="intervals-icu-oauth-storage")
    store = FileTreeStore(
        data_directory=path,
        key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(path),
        collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(path),
    )
    return FernetEncryptionWrapper(
        key_value=store, fernet=Fernet(key=key), raise_on_decryption_error=False
    )


def build_auth(config: ICUConfig) -> IntervalsOAuthProvider | None:
    """The server's auth provider, or None when OAuth is not configured."""
    if not oauth_enabled(config):
        return None
    allowed = allowed_athletes(config)
    if not allowed:
        raise ValueError(
            "OAuth is configured but no athlete may sign in. Set INTERVALS_ICU_ATHLETE_ID "
            "or INTERVALS_ICU_OAUTH_ALLOWED_ATHLETES."
        )
    redirect_uris = [
        u.strip() for u in config.intervals_icu_oauth_client_redirect_uris.split(",") if u.strip()
    ] or list(DEFAULT_CLIENT_REDIRECT_URIS)
    jwt_key = config.intervals_icu_oauth_jwt_key.strip() or None
    issuer = config.intervals_icu_oauth_issuer_url.strip() or None
    return IntervalsOAuthProvider(
        upstream_authorization_endpoint=AUTHORIZE_URL,
        upstream_token_endpoint=TOKEN_URL,
        upstream_client_id=config.intervals_icu_oauth_client_id.strip(),
        upstream_client_secret=config.intervals_icu_oauth_client_secret.strip(),
        token_verifier=IntervalsTokenVerifier(allowed=allowed),
        base_url=config.intervals_icu_oauth_base_url.strip(),
        issuer_url=issuer,
        token_endpoint_auth_method="client_secret_post",
        forward_resource=False,
        # Intervals.icu wants one comma-separated scope value; FastMCP would
        # space-join a list, so the scope is set here and overrides it.
        extra_authorize_params={"scope": scope_string(config.intervals_icu_tool_profile)},
        allowed_client_redirect_uris=redirect_uris,
        client_storage=_client_storage(config),
        jwt_signing_key=jwt_key,
        require_authorization_consent=True,
    )
