import argparse

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import (
    Column,
    Connection,
    Engine,
    MetaData,
    String,
    Table,
    create_engine,
    inspect,
    select,
    text,
)

from careeros_application.adapters.postgresql.schema import (
    application_history,
    applications,
    applications_approvals,
    metadata,
)

BASE = "0001_application_drafts"
APPROVALS = "0002_application_approvals"
HEAD = "0003_application_status_history"
ledger = Table("application_schema", MetaData(), Column("revision", String(80), primary_key=True))


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", frozen=True, hide_input_in_errors=True
    )
    application_database_url: SecretStr

    @field_validator("application_database_url")
    @classmethod
    def postgres_url(cls, url: SecretStr) -> SecretStr:
        if not url.get_secret_value().startswith("postgresql+psycopg://"):
            raise ValueError("APPLICATION_DATABASE_URL must use PostgreSQL psycopg")
        return url


def _lock(connection: Connection) -> None:
    if connection.dialect.name == "postgresql":
        connection.execute(text("SELECT pg_advisory_xact_lock(851280001)"))
    else:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


class SqlMigrations:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def apply_pending(self) -> None:
        with self._engine.begin() as connection:
            _lock(connection)
            ledger.create(connection, checkfirst=True)
            applied: tuple[str, ...] = tuple(connection.scalars(select(ledger.c.revision)))
            if not applied:
                metadata.create_all(connection, checkfirst=False)
                connection.execute(ledger.insert().values(revision=HEAD))
            elif applied in {(BASE,), (APPROVALS,)}:
                if applied == (BASE,):
                    applications_approvals.create(connection)
                application_history.create(connection)
                connection.execute(ledger.update().values(revision=HEAD))
            elif applied != (HEAD,):
                raise RuntimeError("unexpected application schema revision")

    def verify(self) -> bool:
        with self._engine.connect() as connection:
            inspector = inspect(connection)
            return (
                inspector.has_table(ledger.name)
                and tuple(connection.scalars(select(ledger.c.revision))) == (HEAD,)
                and all(
                    inspector.has_table(table.name)
                    and {column["name"] for column in inspector.get_columns(table.name)}
                    == set(table.c.keys())
                    for table in metadata.tables.values()
                )
            )

    def downgrade(self, *, to_drafts: bool = False, to_approvals: bool = False) -> None:
        with self._engine.begin() as connection:
            _lock(connection)
            if not inspect(connection).has_table(ledger.name):
                return
            applied: tuple[str, ...] = tuple(connection.scalars(select(ledger.c.revision)))
            if applied not in {(BASE,), (APPROVALS,), (HEAD,)}:
                raise RuntimeError("unexpected application schema revision")
            if applied == (HEAD,):
                application_history.drop(connection)
                connection.execute(ledger.update().values(revision=APPROVALS))
            if to_approvals:
                return
            if applied != (BASE,):
                applications_approvals.drop(connection)
                connection.execute(ledger.update().values(revision=BASE))
            if not to_drafts:
                applications.drop(connection)
                ledger.drop(connection)


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate the owned application database")
    parser.add_argument("operation", choices=("upgrade", "downgrade"))
    targets = parser.add_mutually_exclusive_group()
    targets.add_argument("--to-drafts", action="store_true")
    targets.add_argument("--to-approvals", action="store_true")
    args = parser.parse_args()
    if (args.to_drafts or args.to_approvals) and args.operation != "downgrade":
        parser.error("a rollback target requires downgrade")
    engine = create_engine(DatabaseSettings().application_database_url.get_secret_value())
    try:
        migrations = SqlMigrations(engine)
        if args.operation == "upgrade":
            migrations.apply_pending()
            return int(not migrations.verify())
        migrations.downgrade(to_drafts=args.to_drafts, to_approvals=args.to_approvals)
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
