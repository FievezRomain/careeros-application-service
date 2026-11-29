# CareerOS Application Service â€” service overview

## Responsibility

Track application drafts, approvals, submissions, statuses and audit history.

## Data ownership

Application state machine and immutable audit references.

## Interfaces

- Inputs: User-approved application commands and status updates.
- Outputs: Application lifecycle events.
- Dependencies: identity, job, resume, ATS and communication services.

## Contract rules

- APIs and events are versioned.
- Consumers must be idempotent where retries are possible.
- Correlation identifiers are propagated without logging sensitive payloads.
- Authorization and ownership are checked at the service boundary.

## V1 draft registry

`POST /v1/applications` requires `applications:write`, `jobs:read` and one
16–128 character `Idempotency-Key`. Send the exact `opportunityVersionId`
and optionally the boolean `confirmSeparateApplication`. The service asks
the Job API for that owned version and stores its opportunity group.
Creation returns 201 and the owned resource location. A retry with the
same key and effective request returns the same draft with
`Idempotency-Replayed: true`. The key lives with the draft. Use a fresh
key after changing the request.

An active application in the same group produces
`ACTIVE_APPLICATION_EXISTS` unless the caller explicitly confirms a
separate application. The owner-scoped transaction serializes concurrent
creations and persists the key atomically with the draft. Reusing a bound
key with a changed request produces `IDEMPOTENCY_KEY_REUSED`.

`GET /v1/applications` lists owned applications in reverse creation order.
It accepts `pageSize`, the previous page's `cursor` and an optional exact
`opportunityVersionId`. The next cursor is `null` on the last page. A
cursor outside the owner or selected offer scope is rejected.

`GET /v1/applications` and `GET /v1/applications/{applicationId}` require
`applications:read`.
Database reads are scoped to the validated tenant and account. Absent or
differently owned records return the same 404 response. API errors use
Problem Details and logs record only the status and correlation ID.
The same ID is forwarded to the Job API.

Every creation enters the draft state. The domain guards progression to
approval and requires user or provider confirmation for submission.
Rejected, withdrawn and archived states are terminal for the current
phase. The manual status API records changes to the lifecycle.

Set `APPLICATION_DATABASE_URL`, `JOB_API_BASE_URL`, `OIDC_ISSUER`,
`OIDC_AUDIENCE` and `OIDC_JWKS_URL`. The service applies and verifies
adapter-owned schema revisions before reporting readiness. The workspace
publishes the versioned OpenAPI contract.

## V1 package approval receipts

`POST /v1/applications/{applicationId}/approvals` requires
`applications:approve`, `resume:versions:read`, `profile:read` and
`Idempotency-Key`. Send `approved: true` with the exact offer version,
resume ID, resume version and PDF SHA-256 inside `package`.
Set `RESUME_API_BASE_URL` to the Resume service's trusted origin.

The service checks the owned Resume review for current eligibility, its
artifact digest and its existing PDF approval. Ineligible evidence yields
`RESUME_NOT_ELIGIBLE`. A version, offer or digest mismatch yields
`PACKAGE_MISMATCH`. Only drafts and applications ready for approval
can record a receipt. Creating the receipt and advancing the draft are
one transaction.

Read a receipt at the returned `Location` with `applications:read`.
The receipt preserves the actor, date, correlation ID, profile snapshot
and the exact offer and PDF references. The same key and request replay
the original receipt. A regenerated PDF requires a fresh action and key.
External submission requires its own action-time confirmation and fresh
eligibility check.

Migration 0002 adds the approval registry while preserving existing drafts.
The migration runner accepts `downgrade --to-drafts` for the previous
revision. Rollback of the approval table removes its audit data.

## Manual status tracking

`POST /v1/applications/{applicationId}/transitions` requires
`applications:write` and an `Idempotency-Key`. A manual move follows the
lifecycle and requires `confirmSubmitted: true` to declare submission.
The audit event identifies the previous and resulting status, actor,
correlation ID, time and optional note. The event and status update are
committed together, and a repeated key returns the same event.

A correction references the latest manual event for the current status.
It can undo that event or select a valid move from its starting status.
Reopening a terminal phase requires `kind: reopen`, creates a new draft
phase and preserves the earlier entries. If another application in the
same opportunity group is active, confirm the separate application.

Read the entry at its `Location` or page through
`GET /v1/applications/{applicationId}/history` with `applications:read`.
History lists manual records in order. Approval receipts remain available
at their own locations. Migration 0003 adds the history table to the owned
database. Rollback to `--to-approvals` removes manual history while
preserving applications and approval receipts.

## Application data export

An account export can enumerate the owned application list, status history and
retained package approvals through the Application API.
`GET /v1/applications/{applicationId}/approvals` requires `applications:read`.
Pages use `pageSize` and the returned `page.nextCursor`, which is scoped to that
application and owner. The response uses `Cache-Control: no-store`.

## Non-goals

This service does not absorb responsibilities owned by another CareerOS service. Cross-service workflows are coordinated through explicit contracts rather than shared databases.

## Security and privacy

Persist the minimum data required, record provenance, define retention, redact logs and use synthetic examples in this public repository.