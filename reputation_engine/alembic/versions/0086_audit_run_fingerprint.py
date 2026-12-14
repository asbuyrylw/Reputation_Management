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
    # Phase 2.4: "never heard of you" is its own class, and awareness its own number
    op.execute("ALTER TABLE narrative_scores ADD COLUMN IF NOT EXISTS unaware_pct NUMERIC")
    op.execute("ALTER TABLE narrative_scores ADD COLUMN IF NOT EXISTS awareness_pct NUMERIC")
    # Phase 2.6: the move on questions a batch did NOT target, subtracted before crediting it
    op.execute("ALTER TABLE content_impact ADD COLUMN IF NOT EXISTS control_delta NUMERIC")


def downgrade() -> None:
    op.execute("ALTER TABLE content_impact DROP COLUMN IF EXISTS control_delta")
    op.execute("ALTER TABLE narrative_scores DROP COLUMN IF EXISTS awareness_pct")
    op.execute("ALTER TABLE narrative_scores DROP COLUMN IF EXISTS unaware_pct")
    op.execute("ALTER TABLE audit_runs DROP COLUMN IF EXISTS fingerprint")
