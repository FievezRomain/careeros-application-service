import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import httpx2
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import URL, create_engine

from careeros_application.adapters.http import create_app
from careeros_application.adapters.jobs import HttpOwnedOpportunities
from careeros_application.adapters.postgresql.migrations.runner import SqlMigrations
from careeros_application.adapters.postgresql.store import SqlDrafts
from careeros_application.application.drafts import Actor, Drafts
from careeros_application.application.startup import StartApplication

OWNER = "synthetic-owner-token"
OTHER = "synthetic-other-token"
TENANT = "synthetic-other-tenant-token"
READ_ONLY = "synthetic-read-only-token"
WRITE_ONLY = "synthetic-write-only-token"
KEY = "fixture-request-0001"
CORRELATION = str(UUID(int=99))
PATH = "/v1/applications"
SCOPES = frozenset({"applications:read", "applications:write", "jobs:read"})


def token(value: str, key: str = KEY) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {value}",
        "Idempotency-Key": key,
        "X-Correlation-ID": CORRELATION,
    }


class Identity:
    def verify(self, value: str) -> Actor:
        if value not in {OWNER, OTHER, TENANT, READ_ONLY, WRITE_ONLY}:
            raise ValueError("private token validation details")
        scopes = SCOPES
        if value == READ_ONLY:
            scopes = frozenset({"applications:read", "jobs:read"})
        elif value == WRITE_ONLY:
            scopes = frozenset({"applications:write", "jobs:read"})
        return Actor(
            tenant_id=UUID(int=2 if value == TENANT else 1),
            account_id=UUID(int=4 if value == OTHER else 3),
            scopes=scopes,
        )


class ObservedMigrations(SqlMigrations):
    calls = 0

    def apply_pending(self) -> None:
        self.calls += 1
        super().apply_pending()


@pytest.fixture
def api(tmp_path: Path) -> Iterator[tuple[TestClient, list[httpx2.Request]]]:
    engine = create_engine(URL.create("sqlite", database=str(tmp_path / "fixture.db")))
    calls: list[httpx2.Request] = []

    def job(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        version = UUID(request.url.path.rsplit("/", 1)[-1])
        if version.int == 50:
            return httpx2.Response(404, json={"detail": "private offer"})
        if version.int == 51:
            return httpx2.Response(
                200, json={"opportunityId": str(UUID(int=52)), "groupId": str(UUID(int=6))}
            )
        if version.int == 53:
            return httpx2.Response(200, json={"private": "invalid"})
        if version.int == 54:
            return httpx2.Response(302, headers={"Location": "https://different.example.invalid"})
        return httpx2.Response(
            200,
            json={
                "opportunityId": str(version),
                "groupId": str(UUID(int=6)),
                "description": "synthetic non-persisted offer text",
            },
        )

    with httpx2.Client(transport=httpx2.MockTransport(job)) as upstream:
        migrations = ObservedMigrations(engine)
        drafts = Drafts(
            SqlDrafts(engine),
            HttpOwnedOpportunities(upstream, "https://jobs.example.invalid"),
            lambda: datetime(2026, 11, 28, tzinfo=UTC),
        )
        app = create_app(drafts, StartApplication(migrations), Identity(), engine.dispose)
        with TestClient(app) as client:
            assert migrations.calls == 1
            yield client, calls


def test_create_read_and_replay_owned_version(api: tuple[TestClient, list[httpx2.Request]]) -> None:
    client, calls = api
    payload = {"opportunityVersionId": str(UUID(int=10))}
    created = client.post(PATH, headers=token(OWNER), json=payload)
    assert created.status_code == 201
    body = created.json()
    assert set(body) == {
        "applicationId",
        "opportunityGroupId",
        "opportunityVersionId",
        "status",
        "createdAt",
        "separateApplicationConfirmed",
    }
    assert body == {
        "applicationId": str(UUID(body["applicationId"])),
        "opportunityGroupId": str(UUID(int=6)),
        "opportunityVersionId": payload["opportunityVersionId"],
        "status": "draft",
        "createdAt": "2026-11-28T00:00:00Z",
        "separateApplicationConfirmed": False,
    }
    location = f"{PATH}/{body['applicationId']}"
    assert created.headers["location"] == location
    assert created.headers["cache-control"] == "no-store"
    assert calls[0].headers["authorization"] == f"Bearer {OWNER}"
    assert calls[0].headers["x-correlation-id"] == CORRELATION
    assert client.get(location, headers=token(OWNER)).json() == body
    replay = client.post(
        PATH, headers=token(OWNER), json={**payload, "confirmSeparateApplication": False}
    )
    assert replay.status_code == 201 and replay.json() == body
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.headers["location"] == location
    assert len(calls) == 1
    conflict = client.post(
        PATH, headers=token(OWNER), json={**payload, "confirmSeparateApplication": True}
    )
    assert conflict.status_code == 409 and conflict.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


def test_duplicate_group_and_account_isolation(
    api: tuple[TestClient, list[httpx2.Request]],
) -> None:
    client, _ = api
    first = client.post(
        PATH, headers=token(OWNER), json={"opportunityVersionId": str(UUID(int=10))}
    )
    location = first.headers["location"]
    next_version = {"opportunityVersionId": str(UUID(int=11))}
    duplicate = client.post(PATH, headers=token(OWNER, KEY + "-2"), json=next_version)
    assert duplicate.status_code == 409 and duplicate.json()["code"] == "ACTIVE_APPLICATION_EXISTS"
    separate = client.post(
        PATH,
        headers=token(OWNER, KEY + "-3"),
        json={**next_version, "confirmSeparateApplication": True},
    )
    assert separate.status_code == 201 and separate.json()["separateApplicationConfirmed"] is True
    assert separate.headers["location"] != location
    for outsider in (OTHER, TENANT):
        present = client.get(location, headers=token(outsider))
        absent = client.get(f"{PATH}/{UUID(int=999)}", headers=token(outsider))
        assert present.status_code == absent.status_code == 404
        assert present.json()["detail"] == absent.json()["detail"]
        own = client.post(PATH, headers=token(outsider), json=next_version)
        assert own.status_code == 201


def test_list_uses_a_tenant_scoped_cursor_with_equal_creation_times(
    api: tuple[TestClient, list[httpx2.Request]],
) -> None:
    client, _ = api
    ids = []
    for number in (10, 11):
        response = client.post(
            PATH,
            headers=token(OWNER, f"{KEY}-{number}"),
            json={
                "opportunityVersionId": str(UUID(int=number)),
                "confirmSeparateApplication": True,
            },
        )
        assert response.status_code == 201
        ids.append(response.json()["applicationId"])
    ids.sort(reverse=True)
    page = client.get(PATH, headers=token(OWNER), params={"pageSize": 1})
    assert page.status_code == 200
    assert page.json()["items"][0]["applicationId"] == ids[0]
    assert page.json()["page"]["nextCursor"] == ids[0]
    rest = client.get(PATH, headers=token(OWNER), params={"pageSize": 1, "cursor": ids[0]})
    assert rest.status_code == 200
    assert rest.json()["items"][0]["applicationId"] == ids[1]
    assert rest.json()["page"]["nextCursor"] is None
    assert client.get(PATH, headers=token(WRITE_ONLY)).status_code == 403
    assert client.get(PATH, headers=token(TENANT)).json()["items"] == []
    assert client.get(PATH, headers=token(TENANT), params={"cursor": ids[0]}).status_code == 400
    assert client.get(PATH, headers=token(OWNER), params={"pageSize": 101}).status_code == 422


def test_authentication_validation_and_safe_logging(
    api: tuple[TestClient, list[httpx2.Request]], caplog: pytest.LogCaptureFixture
) -> None:
    client, calls = api
    payload = {"opportunityVersionId": str(UUID(int=10))}
    with caplog.at_level(logging.INFO, logger="careeros.application"):
        missing = client.post(PATH, json=payload)
        assert missing.status_code == 401 and missing.headers["www-authenticate"] == "Bearer"
        assert client.post(PATH, headers=token("invalid"), json=payload).status_code == 401
        assert client.post(PATH, headers=token(READ_ONLY), json=payload).status_code == 403
        assert client.get(f"{PATH}/{UUID(int=999)}", headers=token(WRITE_ONLY)).status_code == 403
        bad_key = client.post(PATH, headers=token(OWNER, "short"), json=payload)
        assert bad_key.status_code == 400
        assert (
            client.post(
                PATH, headers=token(OWNER) | {"Content-Type": "application/json"}, content="{"
            ).status_code
            == 400
        )
        for body in (
            {**payload, "status": "submitted"},
            {"opportunity_version_id": payload["opportunityVersionId"]},
            {**payload, "confirmSeparateApplication": "true"},
        ):
            forged = client.post(PATH, headers=token(OWNER), json=body)
            assert forged.status_code == 422
            assert forged.headers["content-type"] == "application/problem+json"
        assert not calls
        valid = client.post(PATH, headers=token(OWNER), json=payload)
        assert valid.status_code == 201 and valid.headers["x-correlation-id"] == CORRELATION
        assert (
            client.patch(
                valid.headers["location"], headers=token(OWNER), json={"status": "submitted"}
            ).status_code
            == 405
        )
    records = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "careeros.application"
    ]
    assert {
        "service": "application-service",
        "correlationId": CORRELATION,
        "status": 201,
    } in records
    for sensitive in (
        OWNER,
        KEY,
        payload["opportunityVersionId"],
        "private token validation details",
    ):
        assert sensitive not in caplog.text


@pytest.mark.parametrize(("version", "status"), [(50, 404), (51, 503), (53, 503), (54, 503)])
def test_owned_offer_failures_are_mapped(
    api: tuple[TestClient, list[httpx2.Request]], version: int, status: int
) -> None:
    client, calls = api
    response = client.post(
        PATH, headers=token(OWNER), json={"opportunityVersionId": str(UUID(int=version))}
    )
    assert response.status_code == status
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["correlationId"] == CORRELATION
    assert "private" not in response.text and len(calls) == 1


def test_health_and_readiness(api: tuple[TestClient, list[httpx2.Request]]) -> None:
    client, _ = api
    assert client.get("/healthz").json() == {"status": "ok"}
    ready = client.get("/readyz")
    assert ready.status_code == 200 and ready.json() == {"status": "ready"}


def test_startup_refuses_unverified_migrations() -> None:
    calls: list[str] = []
    engine = create_engine("sqlite://")

    class Unverified:
        def apply_pending(self) -> None:
            calls.append("apply")

        def verify(self) -> bool:
            calls.append("verify")
            return False

    with httpx2.Client() as upstream:
        drafts = Drafts(
            SqlDrafts(engine),
            HttpOwnedOpportunities(upstream, "https://jobs.example.invalid"),
            lambda: datetime.now(UTC),
        )
        app = create_app(drafts, StartApplication(Unverified()), Identity(), engine.dispose)
        with pytest.raises(RuntimeError, match="schema is incomplete"), TestClient(app):
            pytest.fail("started with an unverified schema")
    assert calls == ["apply", "verify"]
