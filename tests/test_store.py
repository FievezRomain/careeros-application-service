import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from uuid import UUID

import pytest
from pydantic import SecretStr
from sqlalchemy import URL, Engine, create_engine, inspect
from sqlalchemy.engine import make_url

from careeros_application.adapters.postgresql.migrations.runner import HEAD, SqlMigrations, ledger
from careeros_application.adapters.postgresql.schema import applications
from careeros_application.adapters.postgresql.store import SqlDrafts
from careeros_application.application.drafts import (
    Actor,
    DraftRequest,
    Drafts,
    DuplicateApplication,
)

OWNER = Actor(
    tenant_id=UUID(int=1),
    account_id=UUID(int=2),
    scopes=frozenset({"applications:read", "applications:write", "jobs:read"}),
)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    configured = os.environ.get("TEST_APPLICATION_DATABASE_URL")
    uri = (
        make_url(configured)
        if configured
        else URL.create("sqlite", database=str(tmp_path / "application.db"))
    )
    if configured and (uri.database is None or not uri.database.endswith("_test")):
        pytest.fail("the persistent fixture requires an isolated _test database")
    connection = create_engine(uri, hide_parameters=True)
    migrations = SqlMigrations(connection)
    try:
        migrations.downgrade()
        yield connection
    finally:
        migrations.downgrade()
        connection.dispose()


def test_migration_is_repeatable_and_rolls_back(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    assert not migrations.verify()
    migrations.apply_pending()
    migrations.apply_pending()
    assert migrations.verify()
    assert inspect(engine).has_table(applications.name)
    migrations.downgrade()
    assert not migrations.verify()
    assert not inspect(engine).has_table(applications.name)
    migrations.apply_pending()
    assert migrations.verify()


def test_unexpected_revision_is_refused(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    migrations.apply_pending()
    with engine.begin() as connection:
        connection.execute(ledger.update().values(revision="unrecognized_test_revision"))
    try:
        assert not migrations.verify()
        with pytest.raises(RuntimeError, match="unexpected"):
            migrations.apply_pending()
    finally:
        with engine.begin() as connection:
            connection.execute(ledger.update().values(revision=HEAD))


class TwoConcurrentReads:
    def __init__(self) -> None:
        self._barrier = Barrier(2, timeout=10)

    def group_for_version(self, version_id: UUID, bearer: SecretStr, correlation_id: UUID) -> UUID:
        self._barrier.wait()
        return UUID(int=42)


def test_concurrent_commands_resolve_one_active_draft(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    drafts = Drafts(SqlDrafts(engine), TwoConcurrentReads(), lambda: datetime.now(UTC))

    def create(number: int) -> str:
        try:
            application, _ = drafts.create(
                OWNER,
                DraftRequest.model_validate({"opportunityVersionId": UUID(int=number)}),
                f"synthetic-key-{number:04d}",
                SecretStr("synthetic-token"),
                UUID(int=5),
            )
            return application.status.value
        except DuplicateApplication:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(create, [10, 11])) == ["draft", "duplicate"]


def test_concurrent_replays_return_one_identifier(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    drafts = Drafts(SqlDrafts(engine), TwoConcurrentReads(), lambda: datetime.now(UTC))

    def create(number: int) -> tuple[UUID, bool]:
        application, replayed = drafts.create(
            OWNER,
            DraftRequest.model_validate({"opportunityVersionId": UUID(int=10)}),
            "synthetic-key-0001",
            SecretStr("synthetic-token"),
            UUID(int=number),
        )
        return application.application_id, replayed

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(create, [10, 11])
    assert first[0] == second[0]
    assert {first[1], second[1]} == {False, True}
