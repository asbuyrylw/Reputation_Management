"""Phase 5: ai_reach_checks -- can the AI engines reach the published content (robots / firewall per
crawler, llms.txt, sitemap, page liveness / noindex / canonical / Google index).

Revision ID: 0087_ai_reach_checks
Revises: 0086_audit_run_fingerprint
"""
from alembic import op

revision = "0087_ai_reach_checks"
down_revision = "0086_audit_run_fingerprint"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        "CREATE TABLE IF NOT EXISTS ai_reach_checks ("
        " id BIGSERIAL PRIMARY KEY,"
        " business_id BIGINT REFERENCES businesses(id) ON DELETE CASCADE,"
        " checked_at TIMESTAMPTZ DEFAULT now(),"
        " result JSONB)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_ai_reach_biz ON ai_reach_checks (business_id, id DESC)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ai_reach_checks")
