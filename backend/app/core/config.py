"""Application settings loaded from environment variables and `.env` files.

`env_file=("../.env", ".env")` lets commands work from the repository root or from `backend/`.
If both files exist, the later one (`./.env`) wins. Real environment variables override both.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    ENVIRONMENT: Literal["development", "test", "staging", "production"] = "development"

    POSTGRES_USER: str = "veritas"
    POSTGRES_PASSWORD: str = "veritas_secret"
    POSTGRES_DB: str = "veritas_db"
    POSTGRES_HOST: str = "localhost"
    POSTGRES_PORT: int = Field(default=5432, ge=1, le=65535)
    DATABASE_URL: str = "postgresql+asyncpg://veritas:veritas_secret@localhost:5432/veritas_db"

    DB_POOL_SIZE: int = Field(default=10, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=20, ge=0)
    SQL_ECHO: bool = False
    # NullPool opens a fresh connection per session. Use it when one process runs many
    # short-lived event loops (the test suite), where pooled asyncpg connections break.
    DB_NULL_POOL: bool = False

    REDIS_URL: str = "redis://localhost:6379/0"

    UPLOAD_DIR: Path = Path("./storage/uploads")
    DEFAULT_CURRENCY: str = Field(default="INR", pattern=r"^[A-Z]{3}$")
    MAX_UPLOAD_MB: int = Field(default=20, ge=1, le=200)

    # Structured extraction. An empty key switches to the deterministic offline parser.
    ANTHROPIC_API_KEY: str = ""
    CLAUDE_MODEL: str = "claude-haiku-4-5-20251001"

    # Accepts a JSON list or a comma-separated string in the environment.
    CORS_ORIGINS: Annotated[list[str], NoDecode] = ["http://localhost:3000"]

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        if isinstance(value, str):
            text = value.strip()
            if text.startswith("["):
                import json

                return json.loads(text)
            return [origin.strip() for origin in text.split(",") if origin.strip()]
        return value

    @field_validator("DATABASE_URL")
    @classmethod
    def _force_asyncpg_driver(cls, value: str) -> str:
        """Rewrite sync/driverless Postgres URLs to use asyncpg, which the async engine requires."""
        for prefix in ("postgresql+psycopg2://", "postgresql+psycopg://", "postgresql://", "postgres://"):
            if value.startswith(prefix):
                return "postgresql+asyncpg://" + value[len(prefix):]
        if not value.startswith("postgresql+asyncpg://"):
            raise ValueError("DATABASE_URL must be a PostgreSQL URL (postgresql+asyncpg://...)")
        return value

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT == "production"

    @property
    def llm_enabled(self) -> bool:
        return bool(self.ANTHROPIC_API_KEY.strip())

    @property
    def max_upload_bytes(self) -> int:
        return self.MAX_UPLOAD_MB * 1024 * 1024


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
