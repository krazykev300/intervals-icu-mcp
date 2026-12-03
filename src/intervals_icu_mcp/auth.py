"""Authentication and configuration management for Intervals.icu API."""

import os
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv, set_key
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .tool_profile import VALID_TOOL_PROFILES, ToolProfile

DeleteMode = Literal["safe", "full", "none"]
VALID_DELETE_MODES: tuple[DeleteMode, ...] = ("safe", "full", "none")

HttpAuthMode = Literal["off", "link_token", "auto"]
VALID_HTTP_AUTH_MODES: tuple[HttpAuthMode, ...] = ("off", "link_token", "auto")


class ICUConfig(BaseSettings):
    """Intervals.icu API configuration from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    intervals_icu_api_key: str = ""
    intervals_icu_athlete_id: str = ""
    intervals_icu_delete_mode: DeleteMode = "safe"
    intervals_icu_tool_profile: ToolProfile = "coaching"
    intervals_icu_http_auth: HttpAuthMode = "auto"
    intervals_icu_link_token: str = ""
    intervals_icu_identities_file: str = ""

    # Sign in with Intervals.icu (OAuth). All optional; OAuth is on only when the
    # client id, secret and public URL are set. See docs/identities.md.
    intervals_icu_oauth_client_id: str = ""
    intervals_icu_oauth_client_secret: str = ""
    intervals_icu_oauth_base_url: str = ""
    intervals_icu_oauth_issuer_url: str = ""
    intervals_icu_oauth_allowed_athletes: str = ""
    intervals_icu_oauth_state_dir: str = ""
    intervals_icu_oauth_jwt_key: str = ""
    intervals_icu_oauth_client_redirect_uris: str = ""
    # Privacy notice linked from the sign-in consent page. Empty to omit.
    intervals_icu_privacy_url: str = (
        "https://github.com/krazykev300/intervals-icu-mcp/blob/main/docs/privacy.md"
    )

    # Per request only: the bearer token of an OAuth-signed-in athlete. Set by
    # identity.request_config(), never read from the environment.
    intervals_icu_access_token: str = ""

    @field_validator("intervals_icu_delete_mode", mode="before")
    @classmethod
    def _normalize_delete_mode(cls, v: object) -> str:
        if v is None or v == "":
            return "safe"
        normalized = str(v).lower().strip()
        if normalized not in VALID_DELETE_MODES:
            raise ValueError(
                "INTERVALS_ICU_DELETE_MODE must be one of: "
                f"{', '.join(VALID_DELETE_MODES)}. Got: '{v}'"
            )
        return normalized

    @field_validator("intervals_icu_tool_profile", mode="before")
    @classmethod
    def _normalize_tool_profile(cls, v: object) -> str:
        if v is None or v == "":
            return "coaching"
        normalized = str(v).lower().strip()
        if normalized not in VALID_TOOL_PROFILES:
            raise ValueError(
                "INTERVALS_ICU_TOOL_PROFILE must be one of: "
                f"{', '.join(VALID_TOOL_PROFILES)}. Got: '{v}'"
            )
        return normalized

    @field_validator("intervals_icu_http_auth", mode="before")
    @classmethod
    def _normalize_http_auth(cls, v: object) -> str:
        if v is None or v == "":
            return "auto"
        normalized = str(v).lower().strip()
        if normalized not in VALID_HTTP_AUTH_MODES:
            raise ValueError(
                "INTERVALS_ICU_HTTP_AUTH must be one of: "
                f"{', '.join(VALID_HTTP_AUTH_MODES)}. Got: '{v}'"
            )
        return normalized


def load_config() -> ICUConfig:
    """Load configuration from .env file.

    Returns:
        ICUConfig instance with configuration from environment variables
    """
    load_dotenv()
    return ICUConfig()


def validate_credentials(config: ICUConfig) -> bool:
    """Check if credentials are properly configured.

    Args:
        config: ICUConfig instance to validate

    Returns:
        True if credentials are valid, False otherwise
    """
    has_key = bool(config.intervals_icu_api_key) and (
        config.intervals_icu_api_key != "your_api_key_here"
    )
    if not has_key and not config.intervals_icu_access_token:
        return False
    # Do not reject specific athlete id values: any non-empty id may belong to a
    # real athlete (i123456 from .env.example is a valid id someone could own).
    # The API is the authority on whether credentials actually work.
    if not config.intervals_icu_athlete_id:
        return False
    return True


def update_env_key(api_key: str, athlete_id: str | None = None) -> None:
    """Update the .env file with new credentials.

    Args:
        api_key: New API key to save
        athlete_id: Optional athlete ID to save
    """
    env_path = Path.cwd() / ".env"

    # Create .env if it doesn't exist
    if not env_path.exists():
        env_path.touch()

    # Update API key
    set_key(str(env_path), "INTERVALS_ICU_API_KEY", api_key)
    os.environ["INTERVALS_ICU_API_KEY"] = api_key

    # Update athlete ID if provided
    if athlete_id:
        set_key(str(env_path), "INTERVALS_ICU_ATHLETE_ID", athlete_id)
        os.environ["INTERVALS_ICU_ATHLETE_ID"] = athlete_id
