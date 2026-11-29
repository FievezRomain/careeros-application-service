import json
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Protocol, cast
from uuid import UUID, uuid4

from fastapi import Body, Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import SecretStr
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse

from careeros_application.application.approvals import (
    ApplicationNotReviewable,
    ApprovalRequest,
    Approvals,
    InvalidApprovalCursor,
    PackageMismatch,
    Receipt,
    ReceiptPage,
    ResumeNotEligible,
)
from careeros_application.application.drafts import (
    Actor,
    Application,
    ApplicationPage,
    Contract,
    Denied,
    DependencyUnavailable,
    DraftRequest,
    Drafts,
    DuplicateApplication,
    InvalidApplicationCursor,
    NotFound,
    ReplayConflict,
)
from careeros_application.application.startup import StartApplication
from careeros_application.application.tracking import (
    Command,
    InvalidHistoryCursor,
    StaleCorrection,
    StatusEvent,
    StatusPage,
    StatusTracking,
    SubmissionConfirmationRequired,
)
from careeros_application.domain.lifecycle import InvalidTransition

logger = logging.getLogger("careeros.application")
PATH = "/v1/applications"
KEY = re.compile(r"[A-Za-z0-9._:-]{16,128}")


class Identity(Protocol):
    def verify(self, token: str) -> Actor: ...


class Problem(Contract):
    type: str
    title: str
    status: int
    detail: str
    instance: str
    code: str
    correlation_id: UUID


class AuthenticationRequired(Exception):
    pass


class InvalidKey(Exception):
    pass


FAILURES: dict[type[Exception], tuple[int, str, str]] = {
    AuthenticationRequired: (401, "UNAUTHENTICATED", "A valid bearer token is required."),
    Denied: (403, "FORBIDDEN", "The account lacks the required scope."),
    NotFound: (404, "NOT_FOUND", "The requested resource is unavailable."),
    DuplicateApplication: (
        409,
        "ACTIVE_APPLICATION_EXISTS",
        "Confirm a separate application to create another draft for this opportunity.",
    ),
    ReplayConflict: (409, "IDEMPOTENCY_KEY_REUSED", "Use a new key for a different request."),
    ApplicationNotReviewable: (
        409,
        "APPLICATION_NOT_REVIEWABLE",
        "This application phase cannot be approved.",
    ),
    PackageMismatch: (
        409,
        "PACKAGE_MISMATCH",
        "Review the exact opportunity and resume PDF before approving.",
    ),
    ResumeNotEligible: (
        409,
        "RESUME_NOT_ELIGIBLE",
        "The resume is no longer eligible for an application package.",
    ),
    InvalidTransition: (409, "INVALID_TRANSITION", "The current phase does not allow this change."),
    SubmissionConfirmationRequired: (
        409,
        "SUBMISSION_CONFIRMATION_REQUIRED",
        "Explicitly confirm the submission before recording it.",
    ),
    StaleCorrection: (
        409,
        "STALE_CORRECTION",
        "Correct the latest recorded change for the current status.",
    ),
    InvalidApplicationCursor: (
        400,
        "INVALID_APPLICATION_CURSOR",
        "Use a cursor from this application list.",
    ),
    InvalidApprovalCursor: (
        400,
        "INVALID_APPROVAL_CURSOR",
        "Use a cursor from the approvals of this application.",
    ),
    InvalidHistoryCursor: (
        400,
        "INVALID_HISTORY_CURSOR",
        "Use a cursor from this application history.",
    ),
    InvalidKey: (400, "INVALID_IDEMPOTENCY_KEY", "Provide one valid Idempotency-Key header."),
    DependencyUnavailable: (
        503,
        "UNAVAILABLE",
        "The application service is temporarily unavailable.",
    ),
}


def idempotency_key(request: Request) -> str:
    keys = request.headers.getlist("Idempotency-Key")
    if len(keys) != 1 or not KEY.fullmatch(keys[0]):
        raise InvalidKey
    return keys[0]


def correlation(request: Request) -> UUID:
    value: object = request.state.correlation_id
    if not isinstance(value, UUID):
        raise RuntimeError("correlation was not initialized")
    return value


def problem(request: Request, status: int, code: str, detail: str) -> JSONResponse:
    item = Problem(
        type=f"urn:careeros:problem:{code.lower().replace('_', '-')}",
        title=code.replace("_", " ").capitalize(),
        status=status,
        detail=detail,
        instance=f"urn:uuid:{uuid4()}",
        code=code,
        correlation_id=correlation(request),
    )
    return JSONResponse(
        item.model_dump(mode="json", by_alias=True),
        status_code=status,
        media_type="application/problem+json",
        headers={"WWW-Authenticate": "Bearer"} if status == 401 else None,
    )


async def known_failure(request: Request, exc: Exception) -> JSONResponse:
    return problem(request, *FAILURES[type(exc)])


async def invalid_request(request: Request, exc: Exception) -> JSONResponse:
    errors = cast(RequestValidationError, exc).errors()
    malformed = any(
        error["type"] == "json_invalid" or error["loc"][0] == "path" for error in errors
    )
    if malformed:
        return problem(request, 400, "MALFORMED_REQUEST", "The request syntax is invalid.")
    return problem(request, 422, "VALIDATION_FAILED", "One or more fields are invalid.")


async def http_failure(request: Request, error: Exception) -> JSONResponse:
    exc = cast(HTTPException, error)
    if exc.status_code == 405:
        response = problem(request, 405, "METHOD_NOT_ALLOWED", "This method is unavailable.")
        if exc.headers and "Allow" in exc.headers:
            response.headers["Allow"] = exc.headers["Allow"]
        return response
    return problem(request, exc.status_code, "NOT_FOUND", "The requested resource is unavailable.")


def create_app(
    drafts: Drafts,
    startup: StartApplication,
    identity: Identity,
    close: Callable[[], None],
    *,
    approvals: Approvals | None = None,
    tracking: StatusTracking | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            startup.run()
            app.state.ready = True
            yield
        finally:
            app.state.ready = False
            close()

    app = FastAPI(
        title="CareerOS Application API",
        version="1.4.0",
        lifespan=lifespan,
        openapi_url=None,
    )
    app.state.ready = False
    for failure in FAILURES:
        app.add_exception_handler(failure, known_failure)
    app.add_exception_handler(RequestValidationError, invalid_request)
    app.add_exception_handler(HTTPException, http_failure)

    @app.middleware("http")
    async def observed(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        values = request.headers.getlist("X-Correlation-ID")
        try:
            trace = UUID(values[0]) if len(values) == 1 else uuid4()
        except ValueError:
            trace = uuid4()
        request.state.correlation_id = trace
        try:
            response = await call_next(request)
        except Exception:
            response = problem(request, 500, "INTERNAL_ERROR", "An unexpected error occurred.")
        response.headers["X-Correlation-ID"] = str(trace)
        response.headers["Cache-Control"] = "no-store"
        logger.info(
            json.dumps(
                {
                    "service": "application-service",
                    "correlationId": str(trace),
                    "status": response.status_code,
                }
            )
        )
        return response

    def authenticate(request: Request) -> tuple[Actor, SecretStr]:
        values = request.headers.getlist("Authorization")
        if len(values) != 1:
            raise AuthenticationRequired
        scheme, _, token = values[0].partition(" ")
        if scheme.casefold() != "bearer" or not token or any(char.isspace() for char in token):
            raise AuthenticationRequired
        try:
            return identity.verify(token), SecretStr(token)
        except ValueError:
            raise AuthenticationRequired from None

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def ready(request: Request) -> JSONResponse:
        if app.state.ready:
            return JSONResponse({"status": "ready"})
        return problem(request, 503, "UNAVAILABLE", "The application service is starting.")

    @app.get(PATH)
    def list_applications(
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
        page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 20,
        cursor: UUID | None = None,
        version_id: Annotated[UUID | None, Query(alias="opportunityVersionId")] = None,
    ) -> ApplicationPage:
        return drafts.list_owned(credentials[0], version_id, cursor, page_size)

    @app.post(PATH, status_code=201)
    def create_draft(
        request: Request,
        response: Response,
        command: DraftRequest,
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
    ) -> Application:
        actor, bearer = credentials
        application, replayed = drafts.create(
            actor, command, idempotency_key(request), bearer, correlation(request)
        )
        response.headers["Location"] = f"{PATH}/{application.application_id}"
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return application

    @app.get(f"{PATH}/{{application_id}}")
    def read_draft(
        application_id: UUID,
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
    ) -> Application:
        return drafts.read(credentials[0], application_id)

    @app.post(f"{PATH}/{{application_id}}/approvals", status_code=201)
    def approve(
        request: Request,
        response: Response,
        application_id: UUID,
        command: ApprovalRequest,
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
    ) -> Receipt:
        if approvals is None:
            raise DependencyUnavailable
        actor, bearer = credentials
        receipt, replayed = approvals.approve(
            actor, application_id, command, idempotency_key(request), bearer, correlation(request)
        )
        response.headers["Location"] = f"{PATH}/{application_id}/approvals/{receipt.approval_id}"
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return receipt

    @app.get(f"{PATH}/{{application_id}}/approvals")
    def list_approvals(
        application_id: UUID,
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
        page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 20,
        cursor: UUID | None = None,
    ) -> ReceiptPage:
        if approvals is None:
            raise DependencyUnavailable
        return approvals.list_owned(credentials[0], application_id, cursor, page_size)

    @app.get(f"{PATH}/{{application_id}}/approvals/{{approval_id}}")
    def read_approval(
        application_id: UUID,
        approval_id: UUID,
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
    ) -> Receipt:
        if approvals is None:
            raise DependencyUnavailable
        return approvals.read(credentials[0], application_id, approval_id)

    def status_tracking() -> StatusTracking:
        if tracking is None:
            raise DependencyUnavailable
        return tracking

    @app.post(f"{PATH}/{{application_id}}/transitions", status_code=201)
    def record_status(
        request: Request,
        response: Response,
        application_id: UUID,
        command: Annotated[Command, Body()],
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
    ) -> StatusEvent:
        event, replayed = status_tracking().record(
            credentials[0], application_id, command, idempotency_key(request), correlation(request)
        )
        response.headers["Location"] = f"{PATH}/{application_id}/history/{event.transition_id}"
        if replayed:
            response.headers["Idempotency-Replayed"] = "true"
        return event

    @app.get(f"{PATH}/{{application_id}}/history")
    def history(
        application_id: UUID,
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
        page_size: Annotated[int, Query(alias="pageSize", ge=1, le=100)] = 20,
        cursor: UUID | None = None,
    ) -> StatusPage:
        return status_tracking().history(credentials[0], application_id, cursor, page_size)

    @app.get(f"{PATH}/{{application_id}}/history/{{transition_id}}")
    def get_status(
        application_id: UUID,
        transition_id: UUID,
        credentials: Annotated[tuple[Actor, SecretStr], Depends(authenticate)],
    ) -> StatusEvent:
        return status_tracking().read(credentials[0], application_id, transition_id)

    return app
