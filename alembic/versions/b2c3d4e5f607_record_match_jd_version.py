"""Record the description version used by each match."""

import sqlalchemy as sa

from alembic import op

revision = "b2c3d4e5f607"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("process_candidates", sa.Column("match_jd_version", sa.Integer(), nullable=True))
    op.add_column("process_candidates", sa.Column("match_claim_id", sa.Uuid(), nullable=True))
    op.execute(
        """
        UPDATE process_candidates AS pc
        SET match_jd_version = jd.version
        FROM (
            SELECT process_id, min(version) AS version
            FROM job_descriptions
            GROUP BY process_id
            HAVING count(*) = 1
        ) AS jd
        WHERE pc.process_id = jd.process_id
          AND (pc.match_category IS NOT NULL OR jsonb_typeof(pc.match_explanation) = 'object')
        """
    )


def downgrade() -> None:
    op.drop_column("process_candidates", "match_claim_id")
    op.drop_column("process_candidates", "match_jd_version")
