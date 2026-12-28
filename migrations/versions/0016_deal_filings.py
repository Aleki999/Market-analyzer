"""deal filings"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0016'
down_revision = '0015'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('deal_filings',
    sa.Column('accession', sa.Text(), nullable=False),
    sa.Column('form', sa.Text(), nullable=False),
    sa.Column('filed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('parties', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('backfilled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_deal_filings')),
    sa.UniqueConstraint('accession', name=op.f('uq_deal_filings_accession'))
    )
    op.create_index(op.f('ix_deal_filings_filed_at'), 'deal_filings', ['filed_at'], unique=False)


def downgrade():
    op.drop_index(op.f('ix_deal_filings_filed_at'), table_name='deal_filings')
    op.drop_table('deal_filings')
