from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from hashlib import sha256
from typing import Annotated, Literal, Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, ConfigDict, Field, StrictBool, StringConstraints

from careeros_application.application.drafts import (
    Actor,
    Application,
    Contract,
    Denied,
    DuplicateApplication,
    NotFound,
    ReplayConflict,
)
from careeros_application.domain.lifecycle import (
    TERMINAL,
    InvalidTransition,
    Status,
    SubmissionConfirmation,
    transition,
)

Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class ManualCommand(Contract):
    model_config = ConfigDict(validate_by_name=False)
    note: Note | None = None


class TargetCommand(ManualCommand):
    status: Status
    confirm_submitted: StrictBool = False


class Move(TargetCommand):
    kind: Literal["transition"]


class Correct(TargetCommand):
    kind: Literal["correction"]
    corrects_transition_id: UUID


class Reopen(ManualCommand):
    kind: Literal["reopen"]
    confirm_separate_application: StrictBool = False


Command = Annotated[Move | Correct | Reopen, Field(discriminator="kind")]


class StatusEvent(Contract):
    transition_id: UUID
    application_id: UUID
    position: int
    phase: int
    kind: Literal["transition", "correction", "reopen"]
    previous_status: Status
    status: Status
    reported_by: UUID
    reported_at: AwareDatetime
    source: Literal["manual"] = "manual"
    correlation_id: UUID
    note: Note | None = None
    corrects_transition_id: UUID | None = None
    submission_confirmed: bool = False
    separate_application_confirmed: bool = False


class StatusRecord(Contract):
    event: StatusEvent
    fingerprint: str
    correction_base: Status | None


class PageCursor(Contract):
    next_cursor: UUID | None


class StatusPage(Contract):
    items: tuple[StatusEvent, ...]
    page: PageCursor


class SubmissionConfirmationRequired(Exception):
    pass


class StaleCorrection(Exception):
    pass


class InvalidHistoryCursor(Exception):
    pass


class TrackingWriter(Protocol):
    def get(self, application_id: UUID) -> Application | None: ...
    def has_active(self, group_id: UUID) -> bool: ...
    def update_status(self, application_id: UUID, status: Status) -> None: ...
    def status_by_key(self, key: str) -> StatusRecord | None: ...
    def latest_status(self, application_id: UUID) -> StatusRecord | None: ...
    def insert_status(self, record: StatusRecord, key: str) -> None: ...


class TrackingRegistry(Protocol):
    def get(self, actor: Actor, application_id: UUID) -> Application | None: ...
    def get_status(
        self, actor: Actor, application_id: UUID, event_id: UUID
    ) -> StatusRecord | None: ...
    def list_status(
        self, actor: Actor, application_id: UUID, after: int, limit: int
    ) -> tuple[StatusRecord, ...]: ...
    def write(self, actor: Actor) -> AbstractContextManager[TrackingWriter]: ...


def _target(
    current: Status, command: Move | Correct, prior: StatusRecord | None
) -> tuple[Status, Status | None]:
    if command.status == Status.SUBMITTED and not command.confirm_submitted:
        raise SubmissionConfirmationRequired
    confirmation = SubmissionConfirmation.USER if command.confirm_submitted else None
    if not isinstance(command, Correct):
        return transition(current, command.status, confirmation), None

    if (
        prior is None
        or prior.event.transition_id != command.corrects_transition_id
        or prior.event.kind == "reopen"
        or prior.event.status != current
    ):
        raise StaleCorrection
    if command.status == current or (current in TERMINAL and command.status not in TERMINAL):
        raise InvalidTransition("correction cannot retain the status or reopen a closed phase")
    base = prior.correction_base or prior.event.previous_status
    if command.status != base:
        transition(base, command.status, confirmation)
    return command.status, base


class StatusTracking:
    def __init__(self, registry: TrackingRegistry, now: Callable[[], datetime]) -> None:
        self._registry = registry
        self._now = now

    def record(
        self, actor: Actor, application_id: UUID, command: Command, key: str, correlation_id: UUID
    ) -> tuple[StatusEvent, bool]:
        if "applications:write" not in actor.scopes:
            raise Denied

        fingerprint = sha256(command.model_dump_json(by_alias=True).encode()).hexdigest()
        with self._registry.write(actor) as writer:
            replay = writer.status_by_key(key)
            if replay is not None:
                if (
                    replay.event.application_id != application_id
                    or replay.fingerprint != fingerprint
                ):
                    raise ReplayConflict
                return replay.event, True

            application = writer.get(application_id)
            if application is None:
                raise NotFound
            previous = writer.latest_status(application_id)
            position = previous.event.position + 1 if previous else 1
            phase = previous.event.phase if previous else 1
            correction_base = None
            if isinstance(command, Reopen):
                if application.status not in TERMINAL:
                    raise InvalidTransition("only a closed phase can be reopened")
                if (
                    writer.has_active(application.opportunity_group_id)
                    and not command.confirm_separate_application
                ):
                    raise DuplicateApplication
                phase += 1
                target = Status.DRAFT
            else:
                target, correction_base = _target(application.status, command, previous)

            event = StatusEvent(
                transition_id=uuid4(),
                application_id=application_id,
                position=position,
                phase=phase,
                kind=command.kind,
                previous_status=application.status,
                status=target,
                reported_by=actor.account_id,
                reported_at=self._now(),
                correlation_id=correlation_id,
                note=command.note,
                corrects_transition_id=command.corrects_transition_id
                if isinstance(command, Correct)
                else None,
                submission_confirmed=target == Status.SUBMITTED,
                separate_application_confirmed=isinstance(command, Reopen)
                and command.confirm_separate_application,
            )
            writer.insert_status(
                StatusRecord(event=event, fingerprint=fingerprint, correction_base=correction_base),
                key,
            )
            writer.update_status(application_id, target)
        return event, False

    def read(self, actor: Actor, application_id: UUID, event_id: UUID) -> StatusEvent:
        if "applications:read" not in actor.scopes:
            raise Denied
        item = self._registry.get_status(actor, application_id, event_id)
        if item is None:
            raise NotFound
        return item.event

    def history(
        self, actor: Actor, application_id: UUID, cursor: UUID | None, page_size: int
    ) -> StatusPage:
        if "applications:read" not in actor.scopes:
            raise Denied
        if self._registry.get(actor, application_id) is None:
            raise NotFound
        after = 0
        if cursor is not None:
            previous = self._registry.get_status(actor, application_id, cursor)
            if previous is None:
                raise InvalidHistoryCursor
            after = previous.event.position

        records = self._registry.list_status(actor, application_id, after, page_size + 1)
        items = tuple(item.event for item in records[:page_size])
        return StatusPage(
            items=items,
            page=PageCursor(
                next_cursor=items[-1].transition_id if len(records) > page_size else None
            ),
        )
