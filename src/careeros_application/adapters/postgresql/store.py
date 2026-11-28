from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import blake2b
from uuid import UUID

from sqlalchemy import Connection, Engine, RowMapping, func, select
from sqlalchemy.exc import SQLAlchemyError

from careeros_application.adapters.postgresql.schema import applications
from careeros_application.application.drafts import Actor, Application, DependencyUnavailable
from careeros_application.domain.lifecycle import TERMINAL

fields = tuple(applications.c[name] for name in Application.model_fields)


def _application(row: RowMapping | None) -> Application | None:
    if row is None:
        return None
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

    def get(self, application_id: UUID) -> Application | None:
        statement = select(*fields).where(
            *self._scope, applications.c.application_id == application_id
        )
        return _application(self._connection.execute(statement).mappings().one_or_none())

    def by_key(self, key: str) -> Application | None:
        statement = select(*fields).where(*self._scope, applications.c.idempotency_key == key)
        return _application(self._connection.execute(statement).mappings().one_or_none())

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


class SqlDrafts:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def get(self, actor: Actor, application_id: UUID) -> Application | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).get(application_id)
        except SQLAlchemyError:
            raise DependencyUnavailable from None

    def by_key(self, actor: Actor, key: str) -> Application | None:
        try:
            with self._engine.connect() as connection:
                return OwnerDrafts(connection, actor).by_key(key)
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
