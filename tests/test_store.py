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

from careeros_application.adapters.postgresql.migrations.runner import (
    BASE,
    HEAD,
    SqlMigrations,
    ledger,
)
from careeros_application.adapters.postgresql.schema import applications
from careeros_application.adapters.postgresql.store import SqlDrafts
from careeros_application.application.approvals import (
    ApprovalRequest,
    Approvals,
    InvalidApprovalCursor,
    Package,
    Receipt,
    ResumeReview,
)
from careeros_application.application.drafts import (
    Actor,
    Application,
    DraftRequest,
    Drafts,
    DuplicateApplication,
    NotFound,
)
from careeros_application.application.tracking import Move, StatusEvent, StatusTracking
from careeros_application.domain.lifecycle import Status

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


def test_upgrade_and_targeted_rollback_preserve_existing_drafts(engine: Engine) -> None:
    draft = Application(
        application_id=UUID(int=9),
        opportunity_group_id=UUID(int=42),
        opportunity_version_id=UUID(int=10),
        status=Status.DRAFT,
        created_at=datetime.now(UTC),
        separate_application_confirmed=False,
    )
    with engine.begin() as connection:
        ledger.create(connection)
        applications.create(connection)
        connection.execute(ledger.insert().values(revision=BASE))
    registry = SqlDrafts(engine)
    with registry.write(OWNER) as writer:
        writer.insert(draft, "legacy-draft-0001")

    migrations = SqlMigrations(engine)
    assert not migrations.verify()
    migrations.apply_pending()
    assert migrations.verify()
    assert registry.get(OWNER, draft.application_id) == draft
    migrations.downgrade(to_drafts=True)
    assert not migrations.verify()
    assert not inspect(engine).has_table("application_approvals")
    assert registry.get(OWNER, draft.application_id) == draft
    migrations.apply_pending()
    assert migrations.verify()


def test_concurrent_approval_replays_one_receipt_and_keeps_draft_consistent(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    now = datetime.now(UTC)
    draft = Application(
        application_id=UUID(int=9),
        opportunity_group_id=UUID(int=42),
        opportunity_version_id=UUID(int=10),
        status=Status.DRAFT,
        created_at=now,
        separate_application_confirmed=False,
    )
    actor = OWNER.model_copy(
        update={
            "scopes": OWNER.scopes
            | {"applications:approve", "resume:versions:read", "profile:read"}
        }
    )
    registry = SqlDrafts(engine)
    with registry.write(actor) as writer:
        writer.insert(draft, "existing-draft-0001")
    barrier = Barrier(2, timeout=10)
    review_calls: list[UUID] = []

    class Resumes:
        def review(self, package: Package, bearer: SecretStr, correlation_id: UUID) -> ResumeReview:
            review_calls.append(correlation_id)
            return ResumeReview(
                resume_id=package.resume_id,
                version=package.resume_version,
                opportunity_version_id=package.opportunity_version_id,
                profile_snapshot_id=UUID(int=11),
                pdf_sha256=package.pdf_sha256,
                approved_pdf_sha256=package.pdf_sha256,
                approved_at=now,
                current=True,
                eligible_for_package=True,
            )

    approvals = Approvals(registry, Resumes(), lambda: now)
    request = ApprovalRequest.model_validate(
        {
            "approved": True,
            "package": {
                "opportunityVersionId": str(draft.opportunity_version_id),
                "resumeId": str(UUID(int=8)),
                "resumeVersion": 1,
                "pdfSha256": "a" * 64,
            },
        }
    )

    def approve(number: int) -> tuple[Receipt, bool]:
        barrier.wait()
        return approvals.approve(
            actor,
            draft.application_id,
            request,
            "concurrent-approval-0001",
            SecretStr("synthetic-token"),
            UUID(int=number),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(approve, [100, 101])
    assert first[0] == second[0]
    assert {first[1], second[1]} == {False, True}
    assert len(review_calls) == 1
    assert approvals.read(actor, draft.application_id, first[0].approval_id) == first[0]
    page = approvals.list_owned(actor, draft.application_id, None, 1)
    assert page.items == (first[0],)
    assert page.page.next_cursor is None
    assert approvals.list_owned(actor, draft.application_id, first[0].approval_id, 1).items == ()
    with pytest.raises(InvalidApprovalCursor):
        approvals.list_owned(actor, draft.application_id, UUID(int=99), 1)
    outsider = actor.model_copy(update={"tenant_id": UUID(int=98)})
    with pytest.raises(NotFound):
        approvals.list_owned(outsider, draft.application_id, None, 1)
    updated = registry.get(actor, draft.application_id)
    assert updated is not None and updated.status == Status.READY_FOR_APPROVAL


def test_history_migration_rolls_back_to_approval_revision(engine: Engine) -> None:
    migrations = SqlMigrations(engine)
    migrations.apply_pending()
    migrations.downgrade(to_approvals=True)
    assert inspect(engine).has_table("application_approvals")
    assert not inspect(engine).has_table("application_status_history")
    assert not migrations.verify()
    migrations.apply_pending()
    assert migrations.verify()
    assert inspect(engine).has_table("application_status_history")


def test_concurrent_tracking_replays_one_entry_and_updates_status(engine: Engine) -> None:
    SqlMigrations(engine).apply_pending()
    instant = datetime.now(UTC)
    draft = Application(
        application_id=UUID(int=9),
        opportunity_group_id=UUID(int=42),
        opportunity_version_id=UUID(int=10),
        status=Status.READY_FOR_APPROVAL,
        created_at=instant,
        separate_application_confirmed=False,
    )
    registry = SqlDrafts(engine)
    with registry.write(OWNER) as writer:
        writer.insert(draft, "existing-draft-0001")
    tracking = StatusTracking(registry, lambda: instant)
    command = Move.model_validate(
        {
            "kind": "transition",
            "status": "submitted",
            "confirmSubmitted": True,
        }
    )
    barrier = Barrier(2, timeout=10)

    def submit(number: int) -> tuple[StatusEvent, bool]:
        barrier.wait()
        return tracking.record(
            OWNER, draft.application_id, command, "tracking-replay-0001", UUID(int=number)
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(submit, [100, 101])
    assert first[0] == second[0]
    assert {first[1], second[1]} == {False, True}
    assert tracking.history(OWNER, draft.application_id, None, 20).items == (first[0],)
    updated = registry.get(OWNER, draft.application_id)
    assert updated is not None and updated.status == Status.SUBMITTED
