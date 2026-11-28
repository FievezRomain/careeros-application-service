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

`GET /v1/applications/{applicationId}` requires `applications:read`.
Database reads are scoped to the validated tenant and account. Absent or
differently owned records return the same 404 response. API errors use
Problem Details and logs record only the status and correlation ID.
The same ID is forwarded to the Job API.

Every creation enters the draft state. The domain guards progression to
approval and requires user or provider confirmation for submission.
Rejected, withdrawn and archived states are terminal for the current
phase. Approval actions and manual transition/history endpoints are
separate stories.

Set `APPLICATION_DATABASE_URL`, `JOB_API_BASE_URL`, `OIDC_ISSUER`,
`OIDC_AUDIENCE` and `OIDC_JWKS_URL`. The service applies and verifies
adapter-owned schema revisions before reporting readiness. The workspace
publishes the versioned OpenAPI contract.

## Non-goals

This service does not absorb responsibilities owned by another CareerOS service. Cross-service workflows are coordinated through explicit contracts rather than shared databases.

## Security and privacy

Persist the minimum data required, record provenance, define retention, redact logs and use synthetic examples in this public repository.