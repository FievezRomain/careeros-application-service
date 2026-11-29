from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Annotated, Protocol
from uuid import UUID, uuid4

from pydantic import AwareDatetime, ConfigDict, Field, SecretStr, StrictBool, field_validator

from careeros_application.application.drafts import (
    Actor,
    Application,
    ApplicationCursor,
    Contract,
    Denied,
    NotFound,
    ReplayConflict,
)
from careeros_application.domain.lifecycle import Status, transition

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
VersionNumber = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]


class Package(Contract):
    model_config = ConfigDict(validate_by_name=False)
    opportunity_version_id: UUID
    resume_id: UUID
    resume_version: VersionNumber
    pdf_sha256: Digest


class ApprovalRequest(Contract):
    approved: StrictBool
    package: Package

    @field_validator("approved")
    @classmethod
    def explicit_confirmation(cls, value: bool) -> bool:
        if not value:
            raise ValueError("approval requires explicit confirmation")
        return value


class Receipt(Contract):
    approval_id: UUID
    application_id: UUID
    package: Package
    profile_snapshot_id: UUID
    resume_approved_at: AwareDatetime
    approved_at: AwareDatetime
    approved_by: UUID
    correlation_id: UUID


class ReceiptPage(Contract):
    items: tuple[Receipt, ...]
    page: ApplicationCursor


class ResumeReview(Contract):
    resume_id: UUID
    version: VersionNumber
    opportunity_version_id: UUID | None
    profile_snapshot_id: UUID
    pdf_sha256: Digest | None
    approved_pdf_sha256: Digest | None
    approved_at: AwareDatetime | None
    current: bool
    eligible_for_package: bool


class PackageMismatch(Exception):
    pass


class ResumeNotEligible(Exception):
    pass


class InvalidApprovalCursor(Exception):
    pass


class ApplicationNotReviewable(Exception):
    pass


class ResumeReviews(Protocol):
    def review(self, package: Package, bearer: SecretStr, correlation_id: UUID) -> ResumeReview: ...


class ApprovalWriter(Protocol):
    def get(self, application_id: UUID) -> Application | None: ...

    def approval_by_key(self, key: str) -> Receipt | None: ...

    def insert_approval(self, receipt: Receipt, key: str) -> None: ...

    def update_status(self, application_id: UUID, status: Status) -> None: ...


class ApprovalRegistry(Protocol):
    def get_approval(
        self, actor: Actor, application_id: UUID, approval_id: UUID
    ) -> Receipt | None: ...

    def list_approvals(
        self, actor: Actor, application_id: UUID, cursor: UUID | None, limit: int
    ) -> tuple[Receipt, ...]: ...

    def write(self, actor: Actor) -> AbstractContextManager[ApprovalWriter]: ...


def _reviewable(application: Application | None, package: Package) -> Application:
    if application is None:
        raise NotFound
    if application.opportunity_version_id != package.opportunity_version_id:
        raise PackageMismatch
    if application.status not in {Status.DRAFT, Status.READY_FOR_APPROVAL}:
        raise ApplicationNotReviewable
    return application


def _replay(receipt: Receipt, application_id: UUID, package: Package) -> tuple[Receipt, bool]:
    if receipt.application_id != application_id or receipt.package != package:
        raise ReplayConflict
    return receipt, True


class Approvals:
    def __init__(
        self, registry: ApprovalRegistry, resumes: ResumeReviews, now: Callable[[], datetime]
    ) -> None:
        self._registry = registry
        self._resumes = resumes
        self._now = now

    def approve(
        self,
        actor: Actor,
        application_id: UUID,
        request: ApprovalRequest,
        key: str,
        bearer: SecretStr,
        correlation_id: UUID,
    ) -> tuple[Receipt, bool]:
        if not {"applications:approve", "resume:versions:read", "profile:read"}.issubset(
            actor.scopes
        ):
            raise Denied
        package = request.package
        with self._registry.write(actor) as writer:
            replay = writer.approval_by_key(key)
            if replay is not None:
                return _replay(replay, application_id, package)
            application = _reviewable(writer.get(application_id), package)
            review = self._resumes.review(package, bearer, correlation_id)
            if not (
                review.current and review.eligible_for_package and review.approved_at is not None
            ):
                raise ResumeNotEligible
            if (
                review.resume_id != package.resume_id
                or review.version != package.resume_version
                or review.opportunity_version_id != package.opportunity_version_id
                or review.pdf_sha256 != package.pdf_sha256
                or review.approved_pdf_sha256 != package.pdf_sha256
            ):
                raise PackageMismatch
            receipt = Receipt(
                approval_id=uuid4(),
                application_id=application_id,
                package=package,
                profile_snapshot_id=review.profile_snapshot_id,
                resume_approved_at=review.approved_at,
                approved_at=self._now(),
                approved_by=actor.account_id,
                correlation_id=correlation_id,
            )
            writer.insert_approval(receipt, key)
            if application.status == Status.DRAFT:
                writer.update_status(
                    application_id, transition(application.status, Status.READY_FOR_APPROVAL)
                )
        return receipt, False

    def list_owned(
        self, actor: Actor, application_id: UUID, cursor: UUID | None, page_size: int
    ) -> ReceiptPage:
        if "applications:read" not in actor.scopes:
            raise Denied
        records = self._registry.list_approvals(actor, application_id, cursor, page_size + 1)
        items = records[:page_size]
        return ReceiptPage(
            items=items,
            page=ApplicationCursor(
                next_cursor=items[-1].approval_id if len(records) > page_size else None
            ),
        )

    def read(self, actor: Actor, application_id: UUID, approval_id: UUID) -> Receipt:
        if "applications:read" not in actor.scopes:
            raise Denied
        receipt = self._registry.get_approval(actor, application_id, approval_id)
        if receipt is None:
            raise NotFound
        return receipt
