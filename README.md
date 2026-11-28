# CareerOS Application Service

Track application drafts, approvals, submissions, statuses and audit history.

## Scope

- **Owns:** Application state machine and immutable audit references.
- **Inputs:** User-approved application commands and status updates.
- **Outputs:** Application lifecycle events.
- **Dependencies:** identity, job, resume, ATS and communication services.

## Safety baseline

This public repository must never contain secrets, real resumes, real applications or personal data. External communication and application submission always require explicit user approval.

## Documentation

See [docs/overview.md](docs/overview.md) and the central [CareerOS workspace](https://github.com/FievezRomain/careeros-workspace).

## Local development

```powershell
uv sync --locked --all-groups
Copy-Item .env.example .env
uv run uvicorn careeros_application.bootstrap:create --factory --no-access-log
```

Use a dedicated PostgreSQL database and configure Job and OIDC endpoints.
The service applies its migrations before readiness. Run `uv run pytest`
for the SQLite tests or configure `TEST_APPLICATION_DATABASE_URL` with an
isolated database ending in `_test` to exercise PostgreSQL migrations and locking.

## License

Apache-2.0.