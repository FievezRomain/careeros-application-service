from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, BaseModel, ConfigDict, SecretStr, StrictBool
from pydantic.alias_generators import to_camel

from careeros_application.domain.lifecycle import Status


class Contract(BaseModel):
    model_config = ConfigDict(
        extra="forbid", frozen=True, alias_generator=to_camel, validate_by_name=True
    )


class Actor(Contract):
    tenant_id: UUID
    account_id: UUID
    scopes: frozenset[str]


class DraftRequest(Contract):
    model_config = ConfigDict(validate_by_name=False)

    opportunity_version_id: UUID
    confirm_separate_application: StrictBool = False


class Application(Contract):
    application_id: UUID
    opportunity_group_id: UUID
    opportunity_version_id: UUID
    status: Status
    created_at: AwareDatetime
    separate_application_confirmed: bool


class ApplicationCursor(Contract):
    next_cursor: UUID | None


class ApplicationPage(Contract):
    items: tuple[Application, ...]
    page: ApplicationCursor


class InvalidApplicationCursor(Exception):
    pass


class Denied(Exception):
    pass


class NotFound(Exception):
    pass


class DuplicateApplication(Exception):
    pass


class ReplayConflict(Exception):
    pass


class DependencyUnavailable(Exception):
    pass


class OwnedOpportunities(Protocol):
    def group_for_version(
        self, version_id: UUID, bearer: SecretStr, correlation_id: UUID
    ) -> UUID: ...


class DraftWriter(Protocol):
    def by_key(self, key: str) -> Application | None: ...

    def has_active(self, group_id: UUID) -> bool: ...

    def insert(self, application: Application, key: str) -> None: ...


class DraftRegistry(Protocol):
    def get(self, actor: Actor, application_id: UUID) -> Application | None: ...

    def list_owned(
        self, actor: Actor, version_id: UUID | None, cursor: UUID | None, limit: int
    ) -> tuple[Application, ...]: ...

    def by_key(self, actor: Actor, key: str) -> Application | None: ...

    def write(self, actor: Actor) -> AbstractContextManager[DraftWriter]: ...


def _replay(application: Application, request: DraftRequest) -> tuple[Application, bool]:
    if (
        application.opportunity_version_id != request.opportunity_version_id
        or application.separate_application_confirmed != request.confirm_separate_application
    ):
        raise ReplayConflict
    return application.model_copy(update={"status": Status.DRAFT}), True


class Drafts:
    def __init__(
        self, registry: DraftRegistry, offers: OwnedOpportunities, now: Callable[[], datetime]
    ) -> None:
        self._registry = registry
        self._offers = offers
        self._now = now

    def create(
        self, actor: Actor, request: DraftRequest, key: str, bearer: SecretStr, correlation_id: UUID
    ) -> tuple[Application, bool]:
        if not {"applications:write", "jobs:read"}.issubset(actor.scopes):
            raise Denied

        replay = self._registry.by_key(actor, key)
        if replay is not None:
            return _replay(replay, request)

        group = self._offers.group_for_version(
            request.opportunity_version_id, bearer, correlation_id
        )
        with self._registry.write(actor) as writer:
            replay = writer.by_key(key)
            if replay is not None:
                return _replay(replay, request)
            if writer.has_active(group) and not request.confirm_separate_application:
                raise DuplicateApplication
            application = Application(
                application_id=uuid4(),
                opportunity_group_id=group,
                opportunity_version_id=request.opportunity_version_id,
                status=Status.DRAFT,
                created_at=self._now(),
                separate_application_confirmed=request.confirm_separate_application,
            )
            writer.insert(application, key)
        return application, False

    def list_owned(
        self, actor: Actor, version_id: UUID | None, cursor: UUID | None, page_size: int
    ) -> ApplicationPage:
        if "applications:read" not in actor.scopes:
            raise Denied
        records = self._registry.list_owned(actor, version_id, cursor, page_size + 1)
        items = records[:page_size]
        return ApplicationPage(
            items=items,
            page=ApplicationCursor(
                next_cursor=items[-1].application_id if len(records) > page_size else None
            ),
        )

    def read(self, actor: Actor, application_id: UUID) -> Application:
        if "applications:read" not in actor.scopes:
            raise Denied
        application = self._registry.get(actor, application_id)
        if application is None:
            raise NotFound
        return application
