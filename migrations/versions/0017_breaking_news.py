"""breaking news"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = '0017'
down_revision = '0016'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('breaking_events',
    sa.Column('ticker', sa.Text(), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('event_type', sa.Text(), nullable=False),
    sa.Column('importance', sa.Integer(), nullable=False),
    sa.Column('headline', sa.Text(), nullable=False),
    sa.Column('claims', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('evidence_ids', postgresql.ARRAY(sa.BigInteger()), nullable=False),
    sa.Column('made_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('confirmed_by', sa.Text(), nullable=True),
    sa.Column('told_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("confirmed_by in ('official', 'outlets')", name=op.f('ck_breaking_events_confirmed_by')),
    sa.CheckConstraint("direction in ('bullish', 'bearish', 'unclear')", name=op.f('ck_breaking_events_direction')),
    sa.CheckConstraint("event_type in ('takeover', 'results', 'outlook', 'contract', 'regulator', 'legal', 'product', 'money_trouble', 'leadership', 'security_incident', 'supply', 'policy', 'other')", name=op.f('ck_breaking_events_event_type')),
    sa.CheckConstraint('(confirmed_at is null) = (confirmed_by is null)', name=op.f('ck_breaking_events_confirmed')),
    sa.CheckConstraint('importance between 0 and 3', name=op.f('ck_breaking_events_importance')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_breaking_events'))
    )
    op.create_index(op.f('ix_breaking_events_made_at'), 'breaking_events', ['made_at'], unique=False)
    op.create_index(op.f('ix_breaking_events_ticker_made_at'), 'breaking_events', ['ticker', 'made_at'], unique=False)
    op.create_table('trading_halts',
    sa.Column('symbol', sa.Text(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=False),
    sa.Column('halted_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('first_seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_trading_halts')),
    sa.UniqueConstraint('symbol', 'halted_at', 'reason', name=op.f('uq_trading_halts_symbol_halted_at_reason'))
    )
    op.create_table('breaking_reads',
    sa.Column('evidence_id', sa.BigInteger(), nullable=False),
    sa.Column('run_id', sa.BigInteger(), nullable=True),
    sa.Column('read_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('dropped', sa.Text(), nullable=True),
    sa.Column('companies', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.ForeignKeyConstraint(['evidence_id'], ['evidence.id'], name=op.f('fk_breaking_reads_evidence_id')),
    sa.ForeignKeyConstraint(['run_id'], ['agent_runs.id'], name=op.f('fk_breaking_reads_run_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_breaking_reads')),
    sa.UniqueConstraint('evidence_id', name=op.f('uq_breaking_reads_evidence_id'))
    )
    op.create_index(op.f('ix_breaking_reads_read_at'), 'breaking_reads', ['read_at'], unique=False)

    op.create_table('x_posts',
    sa.Column('evidence_id', sa.BigInteger(), nullable=False),
    sa.Column('account', sa.Text(), nullable=False),
    sa.Column('market', sa.Text(), nullable=False),
    sa.Column('links', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('direction', sa.Text(), nullable=False),
    sa.Column('posted_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('seen_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('told_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.CheckConstraint("direction in ('bullish', 'bearish', 'unclear')", name=op.f('ck_x_posts_direction')),
    sa.CheckConstraint("market in ('crypto', 'futures', 'stocks', 'options')", name=op.f('ck_x_posts_market')),
    sa.ForeignKeyConstraint(['evidence_id'], ['evidence.id'], name=op.f('fk_x_posts_evidence_id')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_x_posts')),
    sa.UniqueConstraint('evidence_id', name=op.f('uq_x_posts_evidence_id'))
    )
    op.create_index(op.f('ix_x_posts_posted_at'), 'x_posts', ['posted_at'], unique=False)


def downgrade():
    op.drop_index(op.f('ix_x_posts_posted_at'), table_name='x_posts')
    op.drop_table('x_posts')
    op.drop_index(op.f('ix_breaking_reads_read_at'), table_name='breaking_reads')
    op.drop_table('breaking_reads')
    op.drop_table('trading_halts')
    op.drop_index(op.f('ix_breaking_events_ticker_made_at'), table_name='breaking_events')
    op.drop_index(op.f('ix_breaking_events_made_at'), table_name='breaking_events')
    op.drop_table('breaking_events')
