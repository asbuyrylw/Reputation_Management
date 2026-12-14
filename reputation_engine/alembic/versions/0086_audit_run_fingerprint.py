"""audit_runs.fingerprint: the setup an audit ran with (engines, models, grader, question set)

Revision ID: 0086_audit_run_fingerprint
Revises: 0085_tenant_webhook_settings
Create Date: 2026-12-14
"""
from __future__ import annotations

from alembic import op

revision = "0086_audit_run_fingerprint"
down_revision = "0085_tenant_webhook_settings"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit_runs ADD COLUMN IF NOT EXISTS fingerprint JSONB")


def downgrade() -> None:
    op.execute("ALTER TABLE audit_runs DROP COLUMN IF EXISTS fingerprint")
