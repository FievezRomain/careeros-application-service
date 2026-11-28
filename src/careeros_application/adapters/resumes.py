from typing import Literal
from uuid import UUID

import httpx2
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, ValidationError
from pydantic.alias_generators import to_camel

from careeros_application.application.approvals import Digest, Package, ResumeReview, VersionNumber
from careeros_application.application.drafts import DependencyUnavailable, NotFound


class ReviewBoundary(BaseModel):
    model_config = ConfigDict(extra="ignore", alias_generator=to_camel, strict=True)


class Artifact(ReviewBoundary):
    format: Literal["pdf", "docx"]
    sha256: Digest


class Version(ReviewBoundary):
    resume_id: UUID
    version: VersionNumber
    opportunity_version_id: UUID | None
    profile_snapshot_id: UUID
    artifacts: tuple[Artifact, ...] = Field(min_length=1, max_length=2)


class ResumeApproval(ReviewBoundary):
    approved_at: AwareDatetime
    pdf_sha256: Digest


class Review(ReviewBoundary):
    version: Version
    current: bool
    eligible_for_package: bool
    approval: ResumeApproval | None


class HttpResumeReviews:
    def __init__(self, client: httpx2.Client, base_url: str | None) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/") if base_url else None

    def review(self, package: Package, bearer: SecretStr, correlation_id: UUID) -> ResumeReview:
        if self._base_url is None:
            raise DependencyUnavailable
        try:
            response = self._client.get(
                f"{self._base_url}/v1/resumes/{package.resume_id}/versions/{package.resume_version}/review",
                headers={
                    "Authorization": f"Bearer {bearer.get_secret_value()}",
                    "X-Correlation-ID": str(correlation_id),
                },
                follow_redirects=False,
            )
            if response.status_code in {403, 404}:
                raise NotFound
            if response.status_code != 200:
                raise DependencyUnavailable
            review = Review.model_validate_json(response.content)
        except (httpx2.HTTPError, ValidationError):
            raise DependencyUnavailable from None
        version = review.version
        pdfs = [artifact.sha256 for artifact in version.artifacts if artifact.format == "pdf"]
        if len(pdfs) > 1:
            raise DependencyUnavailable
        return ResumeReview(
            resume_id=version.resume_id,
            version=version.version,
            opportunity_version_id=version.opportunity_version_id,
            profile_snapshot_id=version.profile_snapshot_id,
            pdf_sha256=pdfs[0] if pdfs else None,
            current=review.current,
            eligible_for_package=review.eligible_for_package,
            approved_pdf_sha256=review.approval.pdf_sha256 if review.approval else None,
            approved_at=review.approval.approved_at if review.approval else None,
        )
