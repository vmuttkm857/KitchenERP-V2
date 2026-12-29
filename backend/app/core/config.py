from functools import lru_cache
from pathlib import Path
import os
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, ValidationError, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


PROJECT_ROOT = Path(__file__).resolve().parents[3]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "KitchenERP V2 API"
    app_env: Literal["development", "test", "production", "portable", "windows_native"] = "development"
    app_version: str = "0.1.0"
    database_url: str = "postgresql+psycopg://kitchenerp@localhost:5432/kitchenerp_v2"
    test_database_url: str | None = None
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=5, ge=0)
    db_pool_timeout_seconds: int = Field(default=30, ge=1)
    db_pool_recycle_seconds: int = Field(default=1800, ge=0)
    db_echo: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    media_root: str = str(PROJECT_ROOT / "media")
    jwt_secret: SecretStr | None = None
    jwt_algorithm: Literal["HS256"] = "HS256"
    access_token_minutes: int = Field(default=15, ge=1)
    refresh_token_days: int = Field(default=7, ge=1)
    refresh_cookie_name: str = "kitchenerp_refresh"
    refresh_cookie_secure: bool = False
    refresh_cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    cors_origins: list[str] = ["http://localhost:5173"]

    @model_validator(mode="after")
    def validate_security_settings(self) -> "Settings":
        if not self.database_url.startswith(("postgresql+psycopg://", "postgresql://")):
            raise ValueError("DATABASE_URL must point to PostgreSQL")
        if self.jwt_secret is not None and len(self.jwt_secret.get_secret_value()) < 32:
            raise ValueError("JWT_SECRET must contain at least 32 characters")
        if self.app_env in {"portable", "windows_native"}:
            self.validate_portable_settings()
        if self.app_env == "production":
            missing = [name for name in ("DATABASE_URL", "JWT_SECRET", "CORS_ORIGINS", "MEDIA_ROOT") if not os.getenv(name)]
            if missing:
                raise ValueError(f"Production environment variables are required: {', '.join(missing)}")
            if not self.refresh_cookie_secure:
                raise ValueError("REFRESH_COOKIE_SECURE must be true in production")
            if self.db_echo:
                raise ValueError("DB_ECHO must be false in production")
            if not self.cors_origins or any("localhost" in origin or "127.0.0.1" in origin for origin in self.cors_origins):
                raise ValueError("Production CORS_ORIGINS must contain only explicit production origins")
        if self.refresh_cookie_samesite == "none" and not self.refresh_cookie_secure:
            raise ValueError("SameSite=None requires a Secure refresh cookie")
        if "*" in self.cors_origins:
            raise ValueError("Wildcard CORS origins are forbidden when credentials are enabled")
        return self

    def validate_portable_settings(self) -> None:
        required = (
            "DATABASE_URL", "JWT_SECRET", "CORS_ORIGINS", "MEDIA_ROOT", "REFRESH_COOKIE_NAME",
            "REFRESH_COOKIE_SAMESITE",
        )
        if os.getenv("APP_ENV") != self.app_env or any(not os.getenv(name) for name in required):
            raise ValueError("Portable requires explicit process environment settings")
        if any(name.upper().startswith("PG") for name in os.environ):
            raise ValueError("Portable does not accept inherited libpq environment settings")
        deployment = "windows" if self.app_env == "windows_native" else "portable"
        cookie_prefix = "kitchenerp_native_" if deployment == "windows" else "kitchenerp_portable_"
        try:
            database = make_url(self.database_url)
            port = database.port
        except (ArgumentError, ValueError):
            raise ValueError("Portable PostgreSQL URL is invalid") from None
        if not (
            database.drivername == "postgresql+psycopg"
            and database.host == "127.0.0.1"
            and port is not None and 1024 <= port <= 65535 and port != 5432
            and database.username == f"kitchenerp_{deployment}_owner"
            and database.password
            and database.database == f"kitchenerp_{deployment}"
            and not database.query
        ):
            raise ValueError("Portable requires an independent loopback PostgreSQL database")
        try:
            origin = urlsplit(self.cors_origins[0]) if len(self.cors_origins) == 1 else None
            origin_port = origin.port if origin else None
        except ValueError:
            raise ValueError("Portable origin is invalid") from None
        if (
            origin_port is None or not 1024 <= origin_port <= 65535 or origin_port in {5432, port}
            or self.cors_origins != [f"http://127.0.0.1:{origin_port}"]
        ):
            raise ValueError("Portable requires a single independent loopback HTTP origin")
        if (
            self.jwt_secret is None or self.db_echo or self.test_database_url is not None
            or self.refresh_cookie_samesite != "strict"
            or not self.refresh_cookie_name.startswith(cookie_prefix)
            or len(self.refresh_cookie_name) == len(cookie_prefix)
        ):
            raise ValueError("Portable security settings are incomplete")


@lru_cache
def get_settings() -> Settings:
    if os.getenv("APP_ENV") in {"portable", "windows_native"}:
        try:
            return Settings(_env_file=None)
        except (ValidationError, ValueError) as exc:
            # Report only field locations. Validation errors can carry the raw connection URL.
            fields = ", ".join(
                ".".join(str(part) for part in error["loc"]) or "portable settings"
                for error in exc.errors(include_url=False, include_context=False, include_input=False)
            ) if isinstance(exc, ValidationError) else "portable settings"
            raise RuntimeError(f"Invalid Portable configuration ({fields})") from None
    return Settings()


settings = get_settings()
