from enum import StrEnum


class Status(StrEnum):
    DRAFT = "draft"
    READY_FOR_APPROVAL = "ready_for_approval"
    SUBMITTED = "submitted"
    ACKNOWLEDGED = "acknowledged"
    INTERVIEW = "interview"
    OFFER = "offer"
    REJECTED = "rejected"
    WITHDRAWN = "withdrawn"
    ARCHIVED = "archived"


class SubmissionConfirmation(StrEnum):
    USER = "user"
    PROVIDER = "provider"


class InvalidTransition(ValueError):
    pass


TERMINAL = frozenset({Status.REJECTED, Status.WITHDRAWN, Status.ARCHIVED})
CLOSED = frozenset({Status.WITHDRAWN, Status.ARCHIVED})
TRANSITIONS = {
    Status.DRAFT: CLOSED | {Status.READY_FOR_APPROVAL},
    Status.READY_FOR_APPROVAL: CLOSED | {Status.DRAFT, Status.SUBMITTED},
    Status.SUBMITTED: TERMINAL | {Status.ACKNOWLEDGED, Status.INTERVIEW, Status.OFFER},
    Status.ACKNOWLEDGED: TERMINAL | {Status.INTERVIEW, Status.OFFER},
    Status.INTERVIEW: TERMINAL | {Status.OFFER},
    Status.OFFER: TERMINAL,
}


def transition(
    current: Status, target: Status, confirmation: SubmissionConfirmation | None = None
) -> Status:
    if target not in TRANSITIONS.get(current, frozenset()):
        raise InvalidTransition("transition is unavailable in the current phase")
    if target == Status.SUBMITTED and confirmation not in tuple(SubmissionConfirmation):
        raise InvalidTransition("submission requires confirmation")
    return target
