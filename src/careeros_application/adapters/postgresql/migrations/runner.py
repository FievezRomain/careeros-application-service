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

from careeros_application.adapters.postgresql.schema import applications, metadata

HEAD = "0001_application_drafts"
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
            elif applied != (HEAD,):
                raise RuntimeError("unexpected application schema revision")

    def verify(self) -> bool:
        with self._engine.connect() as connection:
            inspector = inspect(connection)
            return (
                inspector.has_table(ledger.name)
                and tuple(connection.scalars(select(ledger.c.revision))) == (HEAD,)
                and inspector.has_table(applications.name)
                and {column["name"] for column in inspector.get_columns(applications.name)}
                == set(applications.c.keys())
            )

    def downgrade(self) -> None:
        with self._engine.begin() as connection:
            _lock(connection)
            if not inspect(connection).has_table(ledger.name):
                return
            if tuple(connection.scalars(select(ledger.c.revision))) != (HEAD,):
                raise RuntimeError("unexpected application schema revision")
            metadata.drop_all(connection, checkfirst=False)
            ledger.drop(connection)


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate the owned application database")
    parser.add_argument("operation", choices=("upgrade", "downgrade"))
    args = parser.parse_args()
    engine = create_engine(DatabaseSettings().application_database_url.get_secret_value())
    try:
        migrations = SqlMigrations(engine)
        if args.operation == "upgrade":
            migrations.apply_pending()
            return int(not migrations.verify())
        migrations.downgrade()
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
