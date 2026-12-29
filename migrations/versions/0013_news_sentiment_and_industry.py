"""news sentiment and industry"""

import sqlalchemy as sa
from alembic import op

revision = '0013'
down_revision = '0012'
branch_labels = None
depends_on = None

INDUSTRIES = ("materials", "communication", "energy", "financials", "industrials", "technology", "consumer_staples",
              "real_estate", "utilities", "health_care", "consumer_discretionary", "none")


def upgrade():
    op.add_column('triage', sa.Column('sentiment', sa.Text(), nullable=True))
    op.add_column('triage', sa.Column('industry', sa.Text(), nullable=True))
    op.create_check_constraint('sentiment', 'triage', "sentiment IN ('bullish', 'bearish', 'mixed', 'neutral')")
    op.create_check_constraint('industry', 'triage', "industry IN (%s)" % ", ".join(f"'{i}'" for i in INDUSTRIES))


def downgrade():
    op.drop_constraint('industry', 'triage', type_='check')
    op.drop_constraint('sentiment', 'triage', type_='check')
    op.drop_column('triage', 'industry')
    op.drop_column('triage', 'sentiment')
