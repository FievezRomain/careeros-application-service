from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import blake2b
from uuid import UUID

from sqlalchemy import Connection, Engine, RowMapping, func, select, tuple_
from sqlalchemy.engine import ScalarResult
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import ColumnElement

from careeros_application.adapters.postgresql.schema import (
    application_history,
    applications,
    applications_approvals,
)
from careeros_application.application.approvals import InvalidApprovalCursor, Receipt
from careeros_application.application.drafts import (
    Actor,
    Application,
    DependencyUnavailable,
    InvalidApplicationCursor,
    NotFound,
)
from careeros_application.application.tracking import StatusRecord
from careeros_application.domain.lifecycle import TERMINAL, Status

fields = tuple(applications.c[name] for name in Application.model_fields)


def _application(row: RowMapping) -> Application:
    payload = dict(row)
    created = payload["created_at"]
    if isinstance(created, datetime):
        payload["created_at"] = (
            created.replace(tzinfo=UTC) if created.tzinfo is None else (created.astimezone(UTC))
        )
    return Application.model_validate(payload)


class OwnerDrafts:
    def __init__(self, connection: Connection, actor: Actor) -> None:
        self._connection = connection
        self._owner = {
            "tenant_id": actor.tenant_id,
            "account_id": actor.account_id,
        }
        self._scope = (
            applications.c.tenant_id == actor.tenant_id,
            applications.c.account_id == actor.account_id,
        )
        self._approval_scope = (
            applications_approvals.c.tenant_id == actor.tenant_id,
            applications_approvals.c.account_id == actor.account_id,
        )

    def get(self, application_id: UUID) -> Application | None:
        statement = select(*fields).where(
            *self._scope, applications.c.application_id == application_id
        )
        row = self._connection.execute(statement).mappings().one_or_none()
        return _application(row) if row is not None else None

    def list_owned(
        self, version_id: UUID | None, cursor: UUID | None, limit: int
    ) -> tuple[Application, ...]:
        created = applications.c.created_at
        application_id = applications.c.application_id
        statement = select(*fields).where(*self._scope)
        if version_id is not None:
            statement = statement.where(applications.c.opportunity_version_id == version_id)
        if cursor is not None:
            after = self.get(cursor)
            if after is None or (
                version_id is not None and after.opportunity_version_id != version_id
            ):
                raise InvalidApplicationCursor
            statement = statement.where(
                tuple_(created, application_id) < tuple_(after.created_at, after.application_id)
            )
        statement = statement.order_by(created.desc(), application_id.desc()).limit(limit)
        return tuple(_application(row) for row in self._connection.execute(statement).mappings())

    def by_key(self, key: str) -> Application | None:
        statement = select(*fields).where(*self._scope, applications.c.idempotency_key == key)
        row = self._connection.execute(statement).mappings().one_or_none()
        return _application(row) if row is not None else None

    def has_active(self, group_id: UUID) -> bool:
        statement = (
            select(applications.c.application_id)
            .where(
                *self._scope,
                applications.c.opportunity_group_id == group_id,
                applications.c.status.not_in([status.value for status in TERMINAL]),
            )
            .limit(1)
        )
        return self._connection.execute(statement).first() is not None

    def insert(self, application: Application, key: str) -> None:
        self._connection.execute(
            applications.insert().values(
                **self._owner, **application.model_dump(), idempotency_key=key
            )
        )

    def _approval(self, *conditions: ColumnElement[bool]) -> Receipt | None:
        statement = select(applications_approvals.c.payload).where(
            *self._approval_scope,
            *conditions,
        )
        payload = self._connection.execute(statement).scalar_one_or_none()
        return Receipt.model_validate_json(payload) if payload is not None else None

    def approval_by_key(self, key: str) -> Receipt | None:
        return self._approval(applications_approvals.c.idempotency_key == key)

    def get_approval(self, application_id: UUID, approval_id: UUID) -> Receipt | None:
        return self._approval(
            applications_approvals.c.application_id == application_id,
            applications_approvals.c.approval_id == approval_id,
        )

    def list_approvals(
        self, application_id: UUID, cursor: UUID | None, limit: int
    ) -> tuple[Receipt, ...]:
        if self.get(application_id) is None:
            raise NotFound
        table = applications_approvals
        statement = select(table.c.payload).where(
            *self._approval_scope, table.c.application_id == application_id
        )
        if cursor is not None:
            if self.get_approval(application_id, cursor) is None:
                raise InvalidApprovalCursor
            statement = statement.where(table.c.approval_id > cursor)
        payloads: ScalarResult[str] = self._connection.scalars(
            statement.order_by(table.c.approval_id).limit(limit)
        )
        return tuple(Receipt.model_validate_json(payload) for payload in payloads)

    def insert_approval(self, receipt: Receipt, key: str) -> None:
        self._connection.execute(
            applications_approvals.insert().values(
                **self._owner,
                application_id=receipt.application_id,
                approval_id=receipt.approval_id,
                idempotency_key=key,
                payload=receipt.model_dump_json(by_alias=True),
            )
        )

    def update_status(self, application_id: UUID, status: Status) -> None:
        self._connection.execute(
            applications.update()
            .where(
                *self._scope,
                applications.c.application_id == application_id,
            )
            .values(status=status.value)
        )

    def _history(
        self, *conditions: ColumnElement[bool], limit: int = 1, reverse: bool = False
    ) -> tuple[StatusRecord, ...]:
        position = application_history.c.position
        statement = (
            select(application_history.c.payload)
            .where(
                application_history.c.tenant_id == self._owner["tenant_id"],
                application_history.c.account_id == self._owner["account_id"],
                *conditions,
            )
            .order_by(position.desc() if reverse else position)
            .limit(limit)
        )
        payloads: ScalarResult[str] = self._connection.scalars(statement)
        return tuple(StatusRecord.model_validate_json(payload) for payload in payloads)

    def status_by_key(self, key: str) -> StatusRecord | None:
        return next(iter(self._history(application_history.c.idempotency_key == key)), None)

    def latest_status(self, application_id: UUID) -> StatusRecord | None:
        return next(
            iter(
                self._history(application_history.c.application_id == application_id, reverse=True)
            ),
            None,
        )

    def get_status(self, application_id: UUID, event_id: UUID) -> StatusRecord | None:
        return next(
            iter(
                self._history(
                    application_history.c.application_id == application_id,
                    application_history.c.transition_id == event_id,
                )
            ),
            None,
        )

    def list_status(self, application_id: UUID, after: int, limit: int) -> tuple[StatusRecord, ...]:
        return self._history(
            application_history.c.application_id == application_id,
            application_history.c.position > after,
            limit=limit,
        )

    def insert_status(self, record: StatusRecord, key: str) -> None:
        self._connection.execute(
            application_history.insert().values(
                **self._owner,
                application_id=record.event.application_id,
                transition_id=record.event.transition_id,
                position=record.event.position,
                idempotency_key=key,
                payload=record.model_dump_json(by_alias=True),
            )
        )


class SqlDrafts:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get(self, actor: Actor, application_id: UUID) -> Application | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).get(application_id)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def list_owned(
        self, actor: Actor, version_id: UUID | None, cursor: UUID | None, limit: int
    ) -> tuple[Application, ...]:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).list_owned(version_id, cursor, limit)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def by_key(self, actor: Actor, key: str) -> Application | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).by_key(key)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def get_approval(self, actor: Actor, application_id: UUID, approval_id: UUID) -> Receipt | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).get_approval(application_id, approval_id)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def list_approvals(
        self, actor: Actor, application_id: UUID, cursor: UUID | None, limit: int
    ) -> tuple[Receipt, ...]:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).list_approvals(application_id, cursor, limit)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def get_status(self, actor: Actor, application_id: UUID, event_id: UUID) -> StatusRecord | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).get_status(application_id, event_id)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def list_status(
        self, actor: Actor, application_id: UUID, after: int, limit: int
    ) -> tuple[StatusRecord, ...]:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).list_status(application_id, after, limit)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    @contextmanager
    def write(self, actor: Actor) -> Iterator[OwnerDrafts]:
        try:
            with self._engine.begin() as connection:
                if connection.dialect.name == "postgresql":
                    # Serialize commands for an owner even when the first application has no row.
                    scope = blake2b(
                        actor.tenant_id.bytes + actor.account_id.bytes,
                        digest_size=8,
                        person=b"application",
                    ).digest()
                    lock = int.from_bytes(scope, "big", signed=True)
                    connection.execute(select(func.pg_advisory_xact_lock(lock)))
                else:
                    # The isolated SQLite test database uses its native write reservation.
                    connection.exec_driver_sql("BEGIN IMMEDIATE")
                yield OwnerDrafts(connection, actor)
        except SQLAlchemyError:
            raise DependencyUnavailable from None
