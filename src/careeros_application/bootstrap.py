import logging
from datetime import UTC, datetime
from typing import Literal

import httpx2
import jwt
from fastapi import FastAPI
from pydantic import AnyHttpUrl, Field, field_validator
from sqlalchemy import create_engine

from careeros_application.adapters.http import create_app
from careeros_application.adapters.jobs import HttpOwnedOpportunities
from careeros_application.adapters.oidc import OidcVerifier
from careeros_application.adapters.postgresql.migrations.runner import (
    DatabaseSettings,
    SqlMigrations,
)
from careeros_application.adapters.postgresql.store import SqlDrafts
from careeros_application.adapters.resumes import HttpResumeReviews
from careeros_application.application.approvals import Approvals
from careeros_application.application.drafts import Drafts
from careeros_application.application.startup import StartApplication
from careeros_application.application.tracking import StatusTracking


class Settings(DatabaseSettings):
    oidc_issuer: AnyHttpUrl
    oidc_audience: str = Field(min_length=1)
    oidc_jwks_url: AnyHttpUrl
    job_api_base_url: AnyHttpUrl
    resume_api_base_url: AnyHttpUrl | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    @field_validator("oidc_issuer", "oidc_jwks_url", "job_api_base_url", "resume_api_base_url")
    @classmethod
    def trusted_address(cls, url: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if url is None:
            return None
        if url.username or url.password or url.query or url.fragment:
            raise ValueError("service URLs cannot contain credentials, queries or fragments")
        if url.scheme != "https" and url.host not in {"localhost", "127.0.0.1", "[::1]"}:
            raise ValueError("service URLs require HTTPS outside local development")
        return url


def create() -> FastAPI:
    config = Settings()
    logger = logging.getLogger("careeros.application")
    logger.setLevel(config.log_level)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
    logger.propagate = False

    engine = create_engine(
        config.application_database_url.get_secret_value(),
        pool_pre_ping=True,
        isolation_level="READ COMMITTED",
        hide_parameters=True,
    )
    client = httpx2.Client(timeout=5, trust_env=False)
    identity = OidcVerifier(
        jwt.PyJWKClient(str(config.oidc_jwks_url), timeout=5),
        str(config.oidc_issuer).rstrip("/"),
        config.oidc_audience,
    )
    registry = SqlDrafts(engine)

    def now() -> datetime:
        return datetime.now(UTC)

    drafts = Drafts(
        registry,
        HttpOwnedOpportunities(client, str(config.job_api_base_url)),
        now,
    )
    resumes = HttpResumeReviews(
        client, str(config.resume_api_base_url) if config.resume_api_base_url else None
    )

    def close() -> None:
        try:
            client.close()
        finally:
            engine.dispose()

    return create_app(
        drafts,
        StartApplication(SqlMigrations(engine)),
        identity,
        close,
        approvals=Approvals(registry, resumes, now),
        tracking=StatusTracking(registry, now),
    )
