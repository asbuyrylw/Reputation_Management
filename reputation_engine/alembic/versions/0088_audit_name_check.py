"""audit_runs.name_check: who recognized the business from its name alone (asked, never scored)

Revision ID: 0088_audit_name_check
Revises: 0087_ai_reach_checks
Create Date: 2026-12-15
"""
from __future__ import annotations

from alembic import op

revision = "0088_audit_name_check"
down_revision = "0087_ai_reach_checks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE audit_runs ADD COLUMN IF NOT EXISTS name_check JSONB")


def downgrade() -> None:
    op.execute("ALTER TABLE audit_runs DROP COLUMN IF EXISTS name_check")
