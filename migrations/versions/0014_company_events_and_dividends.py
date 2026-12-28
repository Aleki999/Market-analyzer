"""company events and dividends"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0014'
down_revision = '0013'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('company_events',
    sa.Column('ticker', sa.Text(), nullable=False),
    sa.Column('cik', sa.Integer(), nullable=False),
    sa.Column('accession', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('form', sa.Text(), nullable=False),
    sa.Column('filed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('backfilled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('data', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("kind in ('results', 'insider', 'owner', 'other')", name=op.f('ck_company_events_kind')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_company_events')),
    sa.UniqueConstraint('ticker', 'accession', 'kind', name=op.f('uq_company_events_ticker_accession_kind'))
    )
    op.create_index(op.f('ix_company_events_ticker_kind_filed_at'), 'company_events', ['ticker', 'kind', 'filed_at'], unique=False)
    op.create_table('dividends',
    sa.Column('ticker', sa.Text(), nullable=False),
    sa.Column('ex_day', sa.Date(), nullable=False),
    sa.Column('pay_day', sa.Date(), nullable=True),
    sa.Column('amount', sa.Numeric(), nullable=False),
    sa.Column('currency', sa.Text(), nullable=False),
    sa.Column('a_year', sa.Integer(), nullable=True),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_dividends')),
    sa.UniqueConstraint('ticker', 'ex_day', 'amount', 'currency', name=op.f('uq_dividends_ticker_ex_day_amount_currency'))
    )


def downgrade():
    op.drop_table('dividends')
    op.drop_index(op.f('ix_company_events_ticker_kind_filed_at'), table_name='company_events')
    op.drop_table('company_events')
