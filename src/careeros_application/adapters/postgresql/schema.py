from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    Index,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    Uuid,
)

from careeros_application.domain.lifecycle import Status

metadata = MetaData()
applications = Table(
    "applications",
    metadata,
    Column("tenant_id", Uuid(), primary_key=True),
    Column("account_id", Uuid(), primary_key=True),
    Column("application_id", Uuid(), primary_key=True),
    Column("opportunity_group_id", Uuid(), nullable=False),
    Column("opportunity_version_id", Uuid(), nullable=False),
    Column("status", String(32), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("separate_application_confirmed", Boolean(), nullable=False),
    Column("idempotency_key", String(128), nullable=False),
    UniqueConstraint("tenant_id", "account_id", "idempotency_key"),
    CheckConstraint(
        Column("status", String(32)).in_([status.value for status in Status]),
        name="application_status",
    ),
    Index("ix_applications_owner_group", "tenant_id", "account_id", "opportunity_group_id"),
)
