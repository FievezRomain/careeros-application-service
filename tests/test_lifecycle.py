import pytest

from careeros_application.domain.lifecycle import (
    InvalidTransition,
    Status,
    SubmissionConfirmation,
    transition,
)


def test_progression_requires_an_explicitly_confirmed_submission() -> None:
    ready = transition(Status.DRAFT, Status.READY_FOR_APPROVAL)
    with pytest.raises(InvalidTransition, match="confirmation"):
        transition(ready, Status.SUBMITTED)
    with pytest.raises(InvalidTransition):
        transition(Status.DRAFT, Status.SUBMITTED, SubmissionConfirmation.USER)

    submitted = transition(ready, Status.SUBMITTED, SubmissionConfirmation.PROVIDER)
    acknowledged = transition(submitted, Status.ACKNOWLEDGED)
    interview = transition(acknowledged, Status.INTERVIEW)
    assert transition(interview, Status.OFFER) is Status.OFFER


@pytest.mark.parametrize("closed", [Status.REJECTED, Status.WITHDRAWN, Status.ARCHIVED])
def test_terminal_state_requires_a_new_phase(closed: Status) -> None:
    assert transition(Status.INTERVIEW, closed) is closed
    for target in Status:
        with pytest.raises(InvalidTransition):
            transition(closed, target)
