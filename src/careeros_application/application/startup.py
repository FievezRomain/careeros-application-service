from typing import Protocol


class MigrationRunner(Protocol):
    def apply_pending(self) -> None: ...

    def verify(self) -> bool: ...


class StartApplication:
    def __init__(self, migrations: MigrationRunner) -> None:
        self._migrations = migrations

    def run(self) -> None:
        self._migrations.apply_pending()
        if not self._migrations.verify():
            raise RuntimeError("application schema is incomplete")
